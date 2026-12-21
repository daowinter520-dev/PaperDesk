// Query physical memory directly with a small, read-only process.
using System;
using System.Runtime.InteropServices;

class WindowsMemory {
    [StructLayout(LayoutKind.Sequential)]
    struct MemoryStatus {
        public uint length;
        public uint load;
        public ulong totalPhysical;
        public ulong availablePhysical;
        public ulong totalPageFile;
        public ulong availablePageFile;
        public ulong totalVirtual;
        public ulong availableVirtual;
        public ulong availableExtendedVirtual;
    }

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    static extern bool GlobalMemoryStatusEx(ref MemoryStatus status);

    static int Main() {
        MemoryStatus status = new MemoryStatus();
        status.length = (uint)Marshal.SizeOf(typeof(MemoryStatus));
        if (!GlobalMemoryStatusEx(ref status)) return 1;
        Console.WriteLine("{\"available_bytes\":" + status.availablePhysical
            + ",\"total_bytes\":" + status.totalPhysical
            + ",\"source\":\"GlobalMemoryStatusEx\",\"observed_at\":\""
            + DateTime.UtcNow.ToString("o") + "\"}");
        return 0;
    }
}
