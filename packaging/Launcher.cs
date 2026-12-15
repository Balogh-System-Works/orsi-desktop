using System;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Windows.Forms;

[assembly: AssemblyTitle("O.R.S.I. Launcher")]
[assembly: AssemblyProduct("O.R.S.I.")]

internal static class Launcher
{
    [STAThread]
    private static int Main()
    {
        string root = AppDomain.CurrentDomain.BaseDirectory;
        if (!File.Exists(Path.Combine(root, "ORSI.cmd")) ||
            !File.Exists(Path.Combine(root, @"packaging\build-portable-runtime.ps1")))
            return Fail("Setup files are missing. Open O.R.S.I. from the complete installation folder.");

        // Start the existing bootstrap hidden from its first frame. Its console
        // children share that window, while pythonw opens the desktop normally.
        var start = new ProcessStartInfo
        {
            FileName = Path.Combine(Environment.SystemDirectory, "cmd.exe"),
            WorkingDirectory = root,
            Arguments = @"/d /v:off /c .\ORSI.cmd --gui",
            UseShellExecute = true,
            WindowStyle = ProcessWindowStyle.Hidden
        };
        try
        {
            using (Process setup = Process.Start(start))
            {
                if (setup != null)
                {
                    setup.WaitForExit();
                    if (setup.ExitCode == 0) return 0;
                }
            }
        }
        catch (Win32Exception)
        {
            return Fail("Windows could not start setup. Open ORSI.cmd to see the startup diagnostics.");
        }
        return Fail(@"Setup or startup failed. Open ORSI.cmd to retry with diagnostics, or check runtime\.bootstrap\install.log.");
    }

    private static int Fail(string message)
    {
        MessageBox.Show(message, "O.R.S.I. could not start", MessageBoxButtons.OK, MessageBoxIcon.Error);
        return 1;
    }
}
