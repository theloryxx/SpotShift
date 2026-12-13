// Lightweight native Windows windowless launcher for SpotShift.
// Compiled with built-in .NET csc.exe (no external dependencies, no CMD window).

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;
using System.Windows.Forms;

[assembly: AssemblyTitle("SpotShift")]
[assembly: AssemblyProduct("SpotShift")]
[assembly: AssemblyDescription("Free Spotify-to-Spotify Playlist Transfer")]
[assembly: AssemblyVersion("2.0.0.0")]

internal static class Launcher
{
    [STAThread]
    private static int Main(string[] args)
    {
        string baseDir = AppDomain.CurrentDomain.BaseDirectory;
        string script = Path.Combine(baseDir, "app", "run.py");

        if (!File.Exists(script))
        {
            MessageBox.Show(
                "Could not find app\\run.py next to SpotShift.exe.",
                "SpotShift",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
            return 1;
        }

        string pythonw = FindPythonw(baseDir);
        if (string.IsNullOrEmpty(pythonw))
        {
            MessageBox.Show(
                "Python 3.10+ (pythonw.exe) was not found.\nPlease install Python from python.org and try again.",
                "SpotShift",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
            return 1;
        }

        var argBuilder = new StringBuilder();
        argBuilder.Append("-B ");
        argBuilder.Append(QuoteArg(script));
        foreach (string a in args)
        {
            argBuilder.Append(' ');
            argBuilder.Append(QuoteArg(a));
        }

        var psi = new ProcessStartInfo
        {
            FileName = pythonw,
            Arguments = argBuilder.ToString(),
            WorkingDirectory = baseDir,
            UseShellExecute = false,
            CreateNoWindow = true,
        };

        try
        {
            Process.Start(psi);
            return 0;
        }
        catch (Exception ex)
        {
            MessageBox.Show(
                "Failed to start SpotShift:\n" + ex.Message,
                "SpotShift",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
            return 1;
        }
    }

    private static string QuoteArg(string arg)
    {
        if (string.IsNullOrEmpty(arg)) return "\"\"";
        var sb = new StringBuilder();
        sb.Append('"');
        int backslashes = 0;
        foreach (char c in arg)
        {
            if (c == '\\')
            {
                backslashes++;
            }
            else if (c == '"')
            {
                sb.Append('\\', backslashes * 2 + 1);
                sb.Append('"');
                backslashes = 0;
            }
            else
            {
                if (backslashes > 0)
                {
                    sb.Append('\\', backslashes);
                    backslashes = 0;
                }
                sb.Append(c);
            }
        }
        if (backslashes > 0) sb.Append('\\', backslashes * 2);
        sb.Append('"');
        return sb.ToString();
    }

    private static string NormalizeDir(string dir)
    {
        try
        {
            return Path.GetFullPath(dir).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
        }
        catch
        {
            return "";
        }
    }

    private static string FindPythonw(string baseDir)
    {
        string normBase = NormalizeDir(baseDir);
        string normCwd = NormalizeDir(Environment.CurrentDirectory);

        // 1. Prefer trusted standard Python installation folders (prevents CWD/PATH binary planting)
        var trustedRoots = new List<string>
        {
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "Python"),
            Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
            Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86),
        };
        foreach (string root in trustedRoots)
        {
            if (string.IsNullOrEmpty(root) || !Directory.Exists(root)) continue;
            try
            {
                string[] dirs = Directory.GetDirectories(root, "Python3*");
                Array.Sort(dirs);
                Array.Reverse(dirs);
                foreach (string d in dirs)
                {
                    string candidate = Path.Combine(d, "pythonw.exe");
                    if (File.Exists(candidate)) return candidate;
                }
            }
            catch { }
        }

        // 2. Fallback to absolute PATH directories (skipping relative paths, CWD, and app folder)
        string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? "";
        foreach (string rawDir in pathEnv.Split(Path.PathSeparator))
        {
            string trimmed = (rawDir ?? "").Trim().Trim('"');
            if (string.IsNullOrWhiteSpace(trimmed) || !Path.IsPathRooted(trimmed)) continue;
            string normDir = NormalizeDir(trimmed);
            if (string.IsNullOrEmpty(normDir)) continue;
            if (string.Equals(normDir, normBase, StringComparison.OrdinalIgnoreCase)) continue;
            if (string.Equals(normDir, normCwd, StringComparison.OrdinalIgnoreCase)) continue;

            foreach (string exe in new[] { "pythonw.exe", "pyw.exe" })
            {
                try
                {
                    string full = Path.Combine(normDir, exe);
                    if (File.Exists(full)) return full;
                }
                catch { }
            }
        }

        return null;
    }
}
