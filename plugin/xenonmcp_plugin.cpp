// XenonMCP console plugin: virtual gamepad input for consoles whose XBDM lacks `autoinput`
// (RGH / JTAG / Bad Update). Loaded as a DashLaunch plugin.
//
// How it works
// - The PC finds the `XenonMCP.xex` module with XBDM's `modules` command, locates the mailbox
//   below by its magic, and talks to it only with plain `getmem` / `setmem`. The plugin opens no
//   sockets of its own.
// - A plugin thread polls the mailbox, runs requests, plays queued input steps on time, and turns
//   virtual pad changes into keystroke events (with auto-repeat while held).
// - Two detours deliver the input:
//     xam 401 XamInputGetState(user, flags, XINPUT_STATE*): what XInputGetState ends in; games
//       read the pad this way. A bound slot gets the virtual pad (and reads as connected).
//     xam 408 XamInputGetKeystrokeEx(DWORD* user, flags, XINPUT_KEYSTROKE*): what
//       XInputGetKeystroke(Ex) ends in; menus (XUI, Aurora, the dashboard) navigate this way.
//       Synthetic keystrokes are served first, and physical keystrokes from a bound slot are dropped.
//
// Safety
// - At start-up the plugin only resolves the two functions and copies their first instructions
//   into the mailbox. It patches nothing until the PC writes ARM_KEY to `armed`, which the PC does
//   only after checking those instructions.
// - The detour relocates `bl` instructions it displaces and refuses to patch a prologue containing
//   anything else position-dependent (status HOOK_REFUSED).
// - OP_UNHOOK restores the original instructions and disarms, for latency-sensitive games;
//   arming again reinstalls the hooks.
// - Xam's own automation exports (ordinals 981-985) are stubs on retail kernels, so they are not used.

#include <xtl.h>

extern "C" {
DWORD __stdcall ExCreateThread(PHANDLE pHandle, DWORD dwStackSize, LPDWORD lpThreadId, VOID* apiThreadStartup,
                               LPTHREAD_START_ROUTINE lpStartAddress, LPVOID lpParameter, DWORD dwCreationFlagsMod);
VOID XapiThreadStartup(VOID(__cdecl* StartRoutine)(VOID*), VOID* StartContext);
DWORD __stdcall XexGetModuleHandle(PSZ moduleName, PHANDLE hand);
DWORD __stdcall XexGetProcedureAddress(HANDLE hand, DWORD dwOrdinal, PVOID Address);
VOID __stdcall KeSweepIcacheRange(PVOID address, DWORD size);
VOID __stdcall KeSweepDcacheRange(PVOID address, DWORD size);
}

typedef DWORD (*PFN_GETSTATE)(DWORD user, DWORD flags, XINPUT_STATE* state);
typedef DWORD (*PFN_GETKEYEX)(DWORD* user, DWORD flags, XINPUT_KEYSTROKE* key);

#define MAILBOX_VERSION 3
#define MAX_STEPS 256
#define MAX_USERS 4
#define NUM_HOOKS 2
#define KEY_RING 64
#define ARM_KEY 0x41524D31  // "ARM1"
#define ANY_USER_FLAG 0x40000000
#define REPEAT_DELAY_MS 400
#define REPEAT_RATE_MS 100

enum Op {
    OP_NONE = 0,
    OP_BIND = 1,       // user, arg = 1 to also report "connected" with no controller plugged in
    OP_UNBIND = 2,     // user
    OP_SET_STATE = 3,  // user, steps[0]
    OP_QUEUE = 4,      // user, count, steps[0..count), durations_ms[0..count)
    OP_CLEAR = 5,      // user
    OP_UNHOOK = 6,     // restore xam and disarm (no per-input overhead at all)
};

enum HookStatus { HOOK_NONE = 0, HOOK_INSTALLED = 1, HOOK_REFUSED = 2, HOOK_NO_TARGET = 3 };

struct HookInfo {
    DWORD ordinal;
    DWORD target;   // resolved address (0 = not found)
    DWORD status;   // HookStatus
    DWORD calls;    // times the hook ran
    DWORD code[8];  // first instructions of the target, for the PC to check
};

// Every field is big-endian. src/xenonmcp/plugin.py hard-codes these offsets.
struct Mailbox {
    char magic[8];  // "XMCPMBX1"
    DWORD version;
    DWORD heartbeat;
    DWORD armed;        // PC writes ARM_KEY to allow installing the hooks
    DWORD request_seq;  // PC bumps this last, after filling the request fields
    DWORD ack_seq;      // plugin copies request_seq here when done
    DWORD result;       // 0 or an error code below
    DWORD op, user, arg, count;
    DWORD queue_remaining[MAX_USERS];
    DWORD bound[MAX_USERS];
    DWORD keys_injected;
    DWORD keys_dropped;  // physical keystrokes swallowed because their slot is bound
    DWORD reserved[2];
    HookInfo hooks[NUM_HOOKS];  // [0] XamInputGetState, [1] XamInputGetKeystrokeEx
    XINPUT_GAMEPAD steps[MAX_STEPS];
    DWORD durations_ms[MAX_STEPS];
};

C_ASSERT(FIELD_OFFSET(Mailbox, armed) == 16);
C_ASSERT(FIELD_OFFSET(Mailbox, op) == 32);
C_ASSERT(FIELD_OFFSET(Mailbox, queue_remaining) == 48);
C_ASSERT(FIELD_OFFSET(Mailbox, keys_injected) == 80);
C_ASSERT(FIELD_OFFSET(Mailbox, hooks) == 96);
C_ASSERT(sizeof(HookInfo) == 48);
C_ASSERT(FIELD_OFFSET(Mailbox, steps) == 192);
C_ASSERT(FIELD_OFFSET(Mailbox, durations_ms) == 192 + 12 * MAX_STEPS);
C_ASSERT(sizeof(XINPUT_GAMEPAD) == 12);
C_ASSERT(sizeof(XINPUT_KEYSTROKE) == 8);

#define ERR_NOT_ARMED 0xE0000001
#define ERR_BAD_ARGS 0xE0000002
#define ERR_NO_HOOK 0xE0000003

__declspec(align(16)) volatile Mailbox g_mailbox = {
    {'X', 'M', 'C', 'P', 'M', 'B', 'X', '1'}, MAILBOX_VERSION,
};

// ---- virtual pads and keystroke synthesis -----------------------------------------------------

struct HeldKey {
    WORD vk;
    DWORD next_repeat;
};

struct VirtualPad {
    volatile BOOL bound;
    volatile BOOL report_connected;
    volatile DWORD packet;
    XINPUT_GAMEPAD pad;
    XINPUT_GAMEPAD steps[MAX_STEPS];
    DWORD durations[MAX_STEPS];
    DWORD count, next, deadline;
    XINPUT_KEYSTROKE ring[KEY_RING];
    DWORD head, tail;  // ring indices, guarded by g_lock
    HeldKey held[32];
    DWORD held_count;
};
static VirtualPad g_pads[MAX_USERS];
static CRITICAL_SECTION g_lock;
static volatile BOOL g_running = TRUE;

static const struct { WORD mask; WORD vk; } kButtonKeys[] = {
    {XINPUT_GAMEPAD_A, VK_PAD_A}, {XINPUT_GAMEPAD_B, VK_PAD_B}, {XINPUT_GAMEPAD_X, VK_PAD_X},
    {XINPUT_GAMEPAD_Y, VK_PAD_Y}, {XINPUT_GAMEPAD_RIGHT_SHOULDER, VK_PAD_RSHOULDER},
    {XINPUT_GAMEPAD_LEFT_SHOULDER, VK_PAD_LSHOULDER}, {XINPUT_GAMEPAD_DPAD_UP, VK_PAD_DPAD_UP},
    {XINPUT_GAMEPAD_DPAD_DOWN, VK_PAD_DPAD_DOWN}, {XINPUT_GAMEPAD_DPAD_LEFT, VK_PAD_DPAD_LEFT},
    {XINPUT_GAMEPAD_DPAD_RIGHT, VK_PAD_DPAD_RIGHT}, {XINPUT_GAMEPAD_START, VK_PAD_START},
    {XINPUT_GAMEPAD_BACK, VK_PAD_BACK}, {XINPUT_GAMEPAD_LEFT_THUMB, VK_PAD_LTHUMB_PRESS},
    {XINPUT_GAMEPAD_RIGHT_THUMB, VK_PAD_RTHUMB_PRESS},
};

#define STICK_THRESHOLD 0x4000
#define TRIGGER_THRESHOLD 0x20

// The set of virtual keys a pad state holds down, in the same order every time.
static DWORD KeysFor(const XINPUT_GAMEPAD& p, WORD* out) {
    DWORD n = 0;
    for (int i = 0; i < sizeof(kButtonKeys) / sizeof(kButtonKeys[0]); i++)
        if (p.wButtons & kButtonKeys[i].mask) out[n++] = kButtonKeys[i].vk;
    if (p.bLeftTrigger > TRIGGER_THRESHOLD) out[n++] = VK_PAD_LTRIGGER;
    if (p.bRightTrigger > TRIGGER_THRESHOLD) out[n++] = VK_PAD_RTRIGGER;
    SHORT sticks[2][2] = {{p.sThumbLX, p.sThumbLY}, {p.sThumbRX, p.sThumbRY}};
    WORD base[2] = {VK_PAD_LTHUMB_UP, VK_PAD_RTHUMB_UP};  // UP, DOWN, RIGHT, LEFT follow in order
    for (int s = 0; s < 2; s++) {
        LONG x = sticks[s][0], y = sticks[s][1];
        LONG ax = x < 0 ? -x : x, ay = y < 0 ? -y : y;
        if (ax < STICK_THRESHOLD && ay < STICK_THRESHOLD) continue;
        if (ay >= ax) out[n++] = (WORD)(base[s] + (y > 0 ? 0 : 1));
        else out[n++] = (WORD)(base[s] + (x > 0 ? 2 : 3));
    }
    return n;
}

static void PushKey(DWORD user, WORD vk, WORD flags) {
    VirtualPad& v = g_pads[user];
    EnterCriticalSection(&g_lock);
    DWORD next = (v.head + 1) % KEY_RING;
    if (next != v.tail) {  // drop on overflow rather than block
        XINPUT_KEYSTROKE& k = v.ring[v.head];
        k.VirtualKey = vk;
        k.Unicode = 0;
        k.Flags = flags;
        k.UserIndex = (BYTE)user;
        k.HidCode = 0;
        v.head = next;
    }
    LeaveCriticalSection(&g_lock);
}

static BOOL PopKey(DWORD user, XINPUT_KEYSTROKE* out) {
    VirtualPad& v = g_pads[user];
    BOOL got = FALSE;
    EnterCriticalSection(&g_lock);
    if (v.tail != v.head) {
        *out = v.ring[v.tail];
        v.tail = (v.tail + 1) % KEY_RING;
        got = TRUE;
    }
    LeaveCriticalSection(&g_lock);
    return got;
}

static void ClearKeys(DWORD user) {
    EnterCriticalSection(&g_lock);
    g_pads[user].head = g_pads[user].tail = 0;
    g_pads[user].held_count = 0;
    LeaveCriticalSection(&g_lock);
}

// Apply a new pad state: key-down for newly held keys, key-up for released ones.
static void SetPad(DWORD user, const XINPUT_GAMEPAD& pad) {
    VirtualPad& v = g_pads[user];
    WORD now[32];
    DWORD n = KeysFor(pad, now);
    DWORD t = GetTickCount();
    for (DWORD i = 0; i < v.held_count; i++) {  // released
        BOOL still = FALSE;
        for (DWORD j = 0; j < n; j++) still |= (now[j] == v.held[i].vk);
        if (!still) PushKey(user, v.held[i].vk, XINPUT_KEYSTROKE_KEYUP);
    }
    HeldKey held[32];
    DWORD held_count = 0;
    for (DWORD j = 0; j < n; j++) {  // pressed (or still held: keep its repeat timer)
        HeldKey h = {now[j], t + REPEAT_DELAY_MS};
        BOOL was = FALSE;
        for (DWORD i = 0; i < v.held_count; i++)
            if (v.held[i].vk == now[j]) { h = v.held[i]; was = TRUE; }
        if (!was) PushKey(user, now[j], XINPUT_KEYSTROKE_KEYDOWN);
        held[held_count++] = h;
    }
    for (DWORD i = 0; i < held_count; i++) v.held[i] = held[i];
    v.held_count = held_count;
    v.pad = pad;
    v.packet++;
}

static void RepeatHeldKeys(DWORD user) {
    VirtualPad& v = g_pads[user];
    DWORD t = GetTickCount();
    for (DWORD i = 0; i < v.held_count; i++) {
        if ((LONG)(t - v.held[i].next_repeat) >= 0) {
            PushKey(user, v.held[i].vk, XINPUT_KEYSTROKE_KEYDOWN | XINPUT_KEYSTROKE_REPEAT);
            v.held[i].next_repeat = t + REPEAT_RATE_MS;
        }
    }
}

// ---- detours ----------------------------------------------------------------------------------

// Executable space for the trampolines: up to 4 relocated instructions (4 words each) + jump back.
#define NOP6 __emit(0x60000000); __emit(0x60000000); __emit(0x60000000); __emit(0x60000000); __emit(0x60000000); __emit(0x60000000);
static __declspec(noinline) DWORD Trampoline0(DWORD, DWORD, XINPUT_STATE*) { NOP6 NOP6 NOP6 NOP6 return 0; }
static __declspec(noinline) DWORD Trampoline1(DWORD*, DWORD, XINPUT_KEYSTROKE*) { NOP6 NOP6 NOP6 NOP6 return 1; }

static DWORD* g_tramps[NUM_HOOKS] = {(DWORD*)Trampoline0, (DWORD*)Trampoline1};
static DWORD g_saved[NUM_HOOKS][4];

static void FlushCode(void* p, DWORD bytes) {
    KeSweepDcacheRange(p, bytes);  // write the new instructions back to memory
    KeSweepIcacheRange(p, bytes);  // and drop stale copies from the instruction cache
}

// lis r11,hi ; ori r11,r11,lo ; mtctr r11 ; bctr(l)
static DWORD* EmitFarBranch(DWORD* at, DWORD target, BOOL link) {
    at[0] = 0x3D600000 | (target >> 16);
    at[1] = 0x616B0000 | (target & 0xFFFF);
    at[2] = 0x7D6903A6;
    at[3] = link ? 0x4E800421 : 0x4E800420;
    return at + 4;
}

static DWORD InstallHook(int h, DWORD hookFn) {
    DWORD* target = (DWORD*)g_mailbox.hooks[h].target;
    if (!target) return HOOK_NO_TARGET;
    DWORD* out = g_tramps[h];
    for (int i = 0; i < 4; i++) {
        DWORD ins = target[i];
        DWORD opcode = ins >> 26;
        DWORD xo = (ins >> 1) & 0x3FF;
        if (opcode == 18) {                           // b / bl
            if ((ins & 3) != 1) return HOOK_REFUSED;  // only relative bl is safe to move
            LONG disp = (LONG)(ins & 0x03FFFFFC);
            if (disp & 0x02000000) disp -= 0x04000000;
            out = EmitFarBranch(out, (DWORD)&target[i] + disp, TRUE);
        } else if (opcode == 16 || (opcode == 19 && (xo == 16 || xo == 528))) {
            return HOOK_REFUSED;  // conditional branch, blr or bctr inside the patched bytes
        } else {
            *out++ = ins;
        }
    }
    EmitFarBranch(out, (DWORD)&target[4], FALSE);
    FlushCode(g_tramps[h], 24 * 4);
    DWORD patch[4];
    for (int i = 0; i < 4; i++) g_saved[h][i] = target[i];
    EmitFarBranch(patch, hookFn, FALSE);
    for (int i = 0; i < 4; i++) target[i] = patch[i];  // plain stores: no W^X on this code
    FlushCode(target, 16);
    return HOOK_INSTALLED;
}

static void RemoveHooks() {
    for (DWORD u = 0; u < MAX_USERS; u++) {
        g_pads[u].bound = FALSE;
        g_pads[u].count = g_pads[u].next = 0;
        ClearKeys(u);
        g_mailbox.bound[u] = 0;
        g_mailbox.queue_remaining[u] = 0;
    }
    for (int h = 0; h < NUM_HOOKS; h++) {
        if (g_mailbox.hooks[h].status == HOOK_INSTALLED) {
            DWORD* target = (DWORD*)g_mailbox.hooks[h].target;
            for (int i = 0; i < 4; i++) target[i] = g_saved[h][i];
            FlushCode(target, 16);  // trampolines stay intact so calls already inside a hook finish
        }
        g_mailbox.hooks[h].status = HOOK_NONE;
    }
}

static DWORD XamInputGetStateHook(DWORD user, DWORD flags, XINPUT_STATE* state) {
    DWORD result = ((PFN_GETSTATE)Trampoline0)(user, flags, state);
    g_mailbox.hooks[0].calls++;
    if (user < MAX_USERS && state && g_pads[user].bound) {
        VirtualPad& v = g_pads[user];
        if (result != ERROR_SUCCESS) {
            if (!v.report_connected) return result;
            result = ERROR_SUCCESS;
        }
        state->dwPacketNumber = v.packet;
        state->Gamepad = v.pad;
    }
    return result;
}

static DWORD XamInputGetKeystrokeExHook(DWORD* user, DWORD flags, XINPUT_KEYSTROKE* key) {
    g_mailbox.hooks[1].calls++;
    if (user && key) {
        DWORD want = *user;
        BOOL any = (flags & ANY_USER_FLAG) || want == XUSER_INDEX_ANY;
        for (DWORD u = 0; u < MAX_USERS; u++) {
            if (!g_pads[u].bound || !(any || want == u)) continue;
            if (PopKey(u, key)) {
                *user = u;
                g_mailbox.keys_injected++;
                return ERROR_SUCCESS;
            }
        }
    }
    DWORD result = ((PFN_GETKEYEX)Trampoline1)(user, flags, key);
    if (result == ERROR_SUCCESS && key && key->UserIndex < MAX_USERS && g_pads[key->UserIndex].bound) {
        g_mailbox.keys_dropped++;  // the slot is driven by XenonMCP: hide the physical key
        return ERROR_EMPTY;
    }
    return result;
}

// ---- mailbox ----------------------------------------------------------------------------------

static DWORD HandleRequest() {
    DWORD op = g_mailbox.op, user = g_mailbox.user, count = g_mailbox.count;
    if (op == OP_UNHOOK) {
        g_mailbox.armed = 0;  // so the thread does not put the hooks straight back
        RemoveHooks();
        return 0;
    }
    if (g_mailbox.armed != ARM_KEY) return ERR_NOT_ARMED;
    if (g_mailbox.hooks[0].status != HOOK_INSTALLED && g_mailbox.hooks[1].status != HOOK_INSTALLED)
        return ERR_NO_HOOK;
    if (user >= MAX_USERS) return ERR_BAD_ARGS;
    VirtualPad& v = g_pads[user];
    XINPUT_GAMEPAD neutral = {0};
    switch (op) {
    case OP_BIND:
        v.count = v.next = 0;
        ClearKeys(user);
        SetPad(user, neutral);
        v.report_connected = g_mailbox.arg != 0;
        v.bound = TRUE;
        g_mailbox.bound[user] = 1;
        return 0;
    case OP_UNBIND:
        v.bound = FALSE;
        v.count = v.next = 0;
        ClearKeys(user);
        g_mailbox.queue_remaining[user] = 0;
        g_mailbox.bound[user] = 0;
        return 0;
    case OP_SET_STATE:
        v.count = v.next = 0;
        g_mailbox.queue_remaining[user] = 0;
        SetPad(user, *(XINPUT_GAMEPAD*)&g_mailbox.steps[0]);
        return 0;
    case OP_QUEUE:
        if (count == 0 || count > MAX_STEPS) return ERR_BAD_ARGS;
        for (DWORD i = 0; i < count; i++) {
            v.steps[i] = *(XINPUT_GAMEPAD*)&g_mailbox.steps[i];
            v.durations[i] = g_mailbox.durations_ms[i];
        }
        v.next = 0;
        v.deadline = 0;
        v.count = count;
        g_mailbox.queue_remaining[user] = count;
        return 0;
    case OP_CLEAR:
        v.count = v.next = 0;
        g_mailbox.queue_remaining[user] = 0;
        return 0;
    }
    return ERR_BAD_ARGS;
}

static void PumpQueues() {
    DWORD now = GetTickCount();
    for (DWORD u = 0; u < MAX_USERS; u++) {
        VirtualPad& v = g_pads[u];
        if (!v.bound) continue;
        if (v.next < v.count && (!v.deadline || (LONG)(now - v.deadline) >= 0)) {
            SetPad(u, v.steps[v.next]);
            v.deadline = now + (v.durations[v.next] ? v.durations[v.next] : 1);
            v.next++;
            g_mailbox.queue_remaining[u] = v.count - v.next;
        }
        RepeatHeldKeys(u);
    }
}

static void Resolve() {
    const DWORD ordinals[NUM_HOOKS] = {401, 408};
    HANDLE xam = NULL;
    for (int h = 0; h < NUM_HOOKS; h++) g_mailbox.hooks[h].ordinal = ordinals[h];
    if (XexGetModuleHandle("xam.xex", &xam) != 0 || !xam) return;
    for (int h = 0; h < NUM_HOOKS; h++) {
        PVOID p = NULL;
        XexGetProcedureAddress(xam, ordinals[h], &p);
        g_mailbox.hooks[h].target = (DWORD)p;
        if (p)
            for (int i = 0; i < 8; i++) g_mailbox.hooks[h].code[i] = ((DWORD*)p)[i];
    }
}

static void __cdecl MainThread(VOID*) {
    Resolve();
    const DWORD hookFns[NUM_HOOKS] = {(DWORD)XamInputGetStateHook, (DWORD)XamInputGetKeystrokeExHook};
    while (g_running) {
        g_mailbox.heartbeat++;
        if (g_mailbox.armed == ARM_KEY)
            for (int h = 0; h < NUM_HOOKS; h++)
                if (g_mailbox.hooks[h].status == HOOK_NONE)
                    g_mailbox.hooks[h].status = InstallHook(h, hookFns[h]);
        if (g_mailbox.request_seq != g_mailbox.ack_seq) {
            DWORD seq = g_mailbox.request_seq;
            __lwsync();  // read the request fields only after seeing the new sequence number
            g_mailbox.result = HandleRequest();
            __lwsync();
            g_mailbox.ack_seq = seq;
        }
        PumpQueues();
        Sleep(2);
    }
}

BOOL APIENTRY DllMain(HANDLE, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        InitializeCriticalSection(&g_lock);
        HANDLE thread = NULL;
        DWORD tid = 0;
        // Flag 2 = system thread, so it keeps running when titles change.
        ExCreateThread(&thread, 0, &tid, (VOID*)XapiThreadStartup, (LPTHREAD_START_ROUTINE)MainThread, NULL, 2);
        if (thread) CloseHandle(thread);
    } else if (reason == DLL_PROCESS_DETACH) {
        g_running = FALSE;
        Sleep(20);
    }
    return TRUE;
}
