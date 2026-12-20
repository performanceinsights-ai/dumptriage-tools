// Lab driver: leaves threads waiting on an ERESOURCE (exclusive and shared waiters, a shared-owner table), a guarded
// mutex, and a WaitAny of a mutant and an event, then bugchecks 0xE2 so the dump holds them all.
typedef unsigned char BOOLEAN; typedef unsigned long ULONG; typedef long NTSTATUS; typedef void *PVOID;
typedef unsigned long long ULONG_PTR; typedef unsigned long long SIZE_T; typedef PVOID HANDLE; typedef long long LONGLONG;
typedef void (*START)(PVOID);
#define API __declspec(dllimport)
API NTSTATUS ExInitializeResourceLite(PVOID);
API BOOLEAN ExAcquireResourceExclusiveLite(PVOID, BOOLEAN);
API BOOLEAN ExAcquireResourceSharedLite(PVOID, BOOLEAN);
API void KeEnterCriticalRegion(void);
API void KeInitializeGuardedMutex(PVOID);
API void KeAcquireGuardedMutex(PVOID);
API void KeInitializeMutex(PVOID, ULONG);
API void KeInitializeEvent(PVOID, int, BOOLEAN);
API NTSTATUS KeWaitForSingleObject(PVOID, int, char, BOOLEAN, LONGLONG *);
API NTSTATUS KeWaitForMultipleObjects(ULONG, PVOID *, int, int, char, BOOLEAN, LONGLONG *, PVOID);
API NTSTATUS KeDelayExecutionThread(char, BOOLEAN, LONGLONG *);
API NTSTATUS PsCreateSystemThread(HANDLE *, ULONG, PVOID, HANDLE, PVOID, START, PVOID);
API NTSTATUS ZwClose(HANDLE);
API PVOID ExAllocatePoolWithTag(int, SIZE_T, ULONG);
API void KeBugCheckEx(ULONG, ULONG_PTR, ULONG_PTR, ULONG_PTR, ULONG_PTR);

static PVOID R1, R2, G, M1, M2, EV, NEVER;

static void sleep_ms(int ms) { LONGLONG t = -10000LL * ms; KeDelayExecutionThread(0, 0, &t); }
static void forever(void) { KeWaitForSingleObject(NEVER, 0, 0, 0, 0); }

// E holds M2, then waits on any of M1 (held by H) and EV (never set, no owner).
static void thread_e(PVOID c) {
  KeWaitForSingleObject(M2, 0, 0, 0, 0);
  sleep_ms(2000);
  PVOID objects[2] = { M1, EV };
  KeWaitForMultipleObjects(2, objects, 1 /* WaitAny */, 0, 0, 0, 0, 0);
  forever();
}
// H holds M1, R1 exclusively and G, then waits on M2 (held by E).
static void thread_h(PVOID c) {
  KeWaitForSingleObject(M1, 0, 0, 0, 0);
  KeEnterCriticalRegion();
  ExAcquireResourceExclusiveLite(R1, 1);
  KeAcquireGuardedMutex(G);
  sleep_ms(4000);
  KeWaitForSingleObject(M2, 0, 0, 0, 0);
  forever();
}
static void thread_b(PVOID c) { sleep_ms(1000); KeEnterCriticalRegion(); ExAcquireResourceExclusiveLite(R1, 1); forever(); }
static void thread_c(PVOID c) { sleep_ms(1000); KeEnterCriticalRegion(); ExAcquireResourceSharedLite(R1, 1); forever(); }
static void thread_d(PVOID c) { sleep_ms(1000); KeAcquireGuardedMutex(G); forever(); }
// S1 and S2 share R2; X asks for it exclusively, so its owners are the owner entry and the owner table.
static void thread_s(PVOID c) { KeEnterCriticalRegion(); ExAcquireResourceSharedLite(R2, 1); forever(); }
static void thread_x(PVOID c) { sleep_ms(1500); KeEnterCriticalRegion(); ExAcquireResourceExclusiveLite(R2, 1); forever(); }
static void thread_k(PVOID c) { sleep_ms(15000); KeBugCheckEx(0xE2, 0x4239, 0x4234, 0, 0); }

// ExAllocatePoolWithTag, not ExAllocatePool2: ExAllocatePool2 is new in build 19041, and Server 2016 and 2019
// would refuse to load the driver. It does not zero the block, so alloc does.
static PVOID alloc(void) {
  volatile char *p = ExAllocatePoolWithTag(512 /* NonPagedPoolNx */, 0x100, 0x3932344c);
  if (p) for (int i = 0; i < 0x100; i++) p[i] = 0;
  return (PVOID)p;
}
static void start(START routine) { HANDLE h; if (PsCreateSystemThread(&h, 0x1fffff, 0, 0, 0, routine, 0) >= 0) ZwClose(h); }

NTSTATUS DriverEntry(PVOID driver, PVOID path) {
  R1 = alloc(); R2 = alloc(); G = alloc(); M1 = alloc(); M2 = alloc(); EV = alloc(); NEVER = alloc();
  if (!R1 || !R2 || !G || !M1 || !M2 || !EV || !NEVER) return 0xC000009A;
  ExInitializeResourceLite(R1); ExInitializeResourceLite(R2);
  KeInitializeGuardedMutex(G);
  KeInitializeMutex(M1, 0); KeInitializeMutex(M2, 0);
  KeInitializeEvent(EV, 1 /* SynchronizationEvent */, 0);
  KeInitializeEvent(NEVER, 0 /* NotificationEvent */, 0);
  start(thread_e); start(thread_h); start(thread_b); start(thread_c); start(thread_d);
  start(thread_s); start(thread_s); start(thread_x); start(thread_k);
  return 0;
}
// An absolute address, so the image has a relocation table: the kernel loads a driver away from its preferred base.
START volatile reloc_anchor = thread_k;
