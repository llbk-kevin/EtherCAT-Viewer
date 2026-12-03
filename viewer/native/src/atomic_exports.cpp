#include <windows.h>
#include <cstdint>

// Windows interlocked 操作同时提供跨处理器原子性和完整内存屏障。
// 调用者负责以读写权限映射内存、验证 8 字节对齐，并保持映射至调用结束。
extern "C" {
__declspec(dllexport) uint64_t ecv_load_u64(volatile LONG64* address) {
    return static_cast<uint64_t>(InterlockedCompareExchange64(address, 0, 0));
}
__declspec(dllexport) void ecv_store_u64(volatile LONG64* address, uint64_t value) {
    InterlockedExchange64(address, static_cast<LONG64>(value));
}
__declspec(dllexport) uint64_t ecv_increment_u64(volatile LONG64* address) {
    return static_cast<uint64_t>(InterlockedIncrement64(address));
}
}
