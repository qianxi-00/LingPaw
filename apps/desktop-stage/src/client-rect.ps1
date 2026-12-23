param([int]$ParentId, [long]$TargetHandle)

$ErrorActionPreference = 'Stop'
$parent = [System.Diagnostics.Process]::GetProcessById($ParentId)
Add-Type -TypeDefinition '
using System;
using System.Runtime.InteropServices;
public static class WindowGeometry {
    [StructLayout(LayoutKind.Sequential)] public struct Rect { public int left, top, right, bottom; }
    [StructLayout(LayoutKind.Sequential)] public struct Point { public int x, y; }
    [DllImport("user32.dll")] static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr handle, out uint pid);
    [DllImport("user32.dll")] static extern bool GetClientRect(IntPtr handle, out Rect rect);
    [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr handle, ref Point point);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr handle);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr handle);
    public static string Read(IntPtr target, uint stagePid) {
        SetThreadDpiAwarenessContext(new IntPtr(-4));
        var handle = target == IntPtr.Zero ? GetForegroundWindow() : target;
        GetWindowThreadProcessId(handle, out uint pid);
        var origin = new Point();
        if (pid == stagePid || IsIconic(handle) || !IsWindowVisible(handle) ||
            !GetClientRect(handle, out Rect rect) || !ClientToScreen(handle, ref origin) ||
            rect.right <= 0 || rect.bottom <= 0) return "null";
        return string.Join(",", handle, origin.x, origin.y, rect.right, rect.bottom);
    }
}'
$last = ''
do {
    $current = [WindowGeometry]::Read([IntPtr]$TargetHandle, $ParentId)
    if ($current -ne $last) {
        [Console]::WriteLine($current)
        $last = $current
    }
} until ($parent.WaitForExit(16))
