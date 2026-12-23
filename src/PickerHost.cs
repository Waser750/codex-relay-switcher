using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;
using System.Runtime.InteropServices;
using System.Text;
class PickerHost {
 [DllImport("kernel32.dll",CharSet=CharSet.Unicode,ExactSpelling=true)]
 static extern int GetPackagesByPackageFamily(string family,ref uint count,IntPtr names,ref uint length,IntPtr buffer);
 [DllImport("kernel32.dll",CharSet=CharSet.Unicode,ExactSpelling=true)]
 static extern int GetPackagePathByFullName(string name,ref uint length,StringBuilder path);
 // MCP workers can inherit CODEX_CLI_PATH without the launcher's private variables.
 // Resolve only the registered installation, never an executable found on PATH.
 static string InstalledCli() {
  const string family="OpenAI.Codex_2p2nqsd0c76g0";
  uint count=0,length=0;
  if(GetPackagesByPackageFamily(family,ref count,IntPtr.Zero,ref length,IntPtr.Zero)!=122
    ||count!=1||length==0||length>32768) return null;
  var names=Marshal.AllocHGlobal(IntPtr.Size);
  var buffer=Marshal.AllocHGlobal((int)length*2);
  try {
   if(GetPackagesByPackageFamily(family,ref count,names,ref length,buffer)!=0||count!=1)return null;
   string name=Marshal.PtrToStringUni(Marshal.ReadIntPtr(names));
   uint size=32768;
   var path=new StringBuilder((int)size);
   if(GetPackagePathByFullName(name,ref size,path)!=0)return null;
   string app=Path.Combine(path.ToString(),"app");
   if(!File.Exists(Path.Combine(app,"ChatGPT.exe")))return null;
   return Path.Combine(app,"resources","codex.exe");
  } finally {Marshal.FreeHGlobal(buffer);Marshal.FreeHGlobal(names);}
 }
 static string Quote(string a) {
  return "\"" + Regex.Replace(a, "(\\\\*)\"|(?:\\\\+)$", m =>
   m.Value.EndsWith("\"") ? new string('\\',2*m.Groups[1].Length+1)+"\"" : m.Value+m.Value) + "\"";
 }
 static int Main(string[] args) {
  string root=AppDomain.CurrentDomain.BaseDirectory;
  string cli=Environment.GetEnvironmentVariable("CRS_REAL_CLI");
  bool bridge=args.Contains("app-server") && !args.Any(x=>x.StartsWith("--startup-") || x=="--print-startup-config" || x=="daemon" || x.StartsWith("generate-"));
  // Tool workers also launch a short-lived app-server to query Codex auth.
  // Only a desktop launch supplies the private selector environment.
  if(String.IsNullOrEmpty(cli) && String.IsNullOrEmpty(Environment.GetEnvironmentVariable("CRS_PYTHON"))
      && String.IsNullOrEmpty(Environment.GetEnvironmentVariable("CRS_RUN_ID"))) {
   bridge=false;
   cli=InstalledCli();
  } else if(!bridge && String.IsNullOrEmpty(cli))cli=InstalledCli();
  if(!File.Exists(cli))return 2;
  string command=string.Join(" ",args.Select(Quote));
  string exe=bridge?Environment.GetEnvironmentVariable("CRS_PYTHON"):cli;
  if(bridge) command="-I -B -u "+Quote(Path.Combine(root,"picker.py"))+" "+command;
  var info=new ProcessStartInfo(exe,command){UseShellExecute=false,CreateNoWindow=true};
  info.EnvironmentVariables.Remove("CODEX_CLI_PATH");
  info.RedirectStandardInput=info.RedirectStandardOutput=info.RedirectStandardError=true;
  using(var p=Process.Start(info)){
   var output=p.StandardOutput.BaseStream.CopyToAsync(Console.OpenStandardOutput());
   var errors=p.StandardError.BaseStream.CopyToAsync(Console.OpenStandardError());
   System.Threading.Tasks.Task.Run(()=>{try{var input=Console.OpenStandardInput(); var buffer=new byte[8192];int n;while((n=input.Read(buffer,0,buffer.Length))>0){p.StandardInput.BaseStream.Write(buffer,0,n);p.StandardInput.BaseStream.Flush();}}catch(IOException){}finally{p.StandardInput.Close();}});
   p.WaitForExit();output.Wait();errors.Wait();return p.ExitCode;
  }
 }
}
