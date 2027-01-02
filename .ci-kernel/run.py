import os, sys, re, json, subprocess, shutil, ctypes
from pathlib import Path

ROOT=Path.cwd()
TARGET=os.environ["TARGET"]
PR=os.environ["PR"]
WIN=os.name=="nt"
LOG=Path(os.environ["RUNNER_TEMP"])/"kernel-logs"
LOG.mkdir(parents=True,exist_ok=True)
results=[]

def cmd(args,check=True):
    print("+", " ".join(map(str,args)),flush=True)
    r=subprocess.run(list(map(str,args)))
    if check and r.returncode:
        raise SystemExit(r.returncode)
    return r.returncode

def git(*args):
    return subprocess.check_output(["git",*args])

def exe():
    candidates=[ROOT/"build/bin/Release/test_kernel.exe",ROOT/"build/bin/test_kernel.exe",ROOT/"build/bin/test_kernel"]
    return next(p for p in candidates if p.exists())

def build():
    cmd(["cmake","--build","build","--config","Release","--target","test_kernel","--parallel",str(os.cpu_count() or 2)])

def run(label,test=None,binary=None):
    binary=binary or exe()
    args=[str(binary),"--log_level=test_suite","--report_level=short"]
    if test: args.append("--run_test="+test)
    env=os.environ.copy()
    env["PATH"]=str(binary.parent)+os.pathsep+env.get("PATH","")
    try:
        r=subprocess.run(args,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,env=env,timeout=300)
        code=r.returncode
        out=r.stdout.decode("utf-8",errors="replace")
    except subprocess.TimeoutExpired as e:
        code=124
        out=(e.stdout or b"").decode("utf-8",errors="replace")+"\ntimeout"
    (LOG/(label+".log")).write_text(out,encoding="utf8")
    entered=re.findall(r'Entering test case "([^"]+)"',out)
    left=re.findall(r'Leaving test case "([^"]+)"',out)
    running=re.search(r"Running (\d+) test cases?",out)
    rec={"label":label,"exit_code":code,"running":int(running.group(1)) if running else None,
         "entered":len(entered),"completed":len(left),
         "details":[l.strip() for l in out.splitlines() if l.startswith("CI_") or "error" in l.lower() or "fatal" in l.lower()][:40]}
    results.append(rec)
    print("=== RESULT",json.dumps(rec),flush=True)
    if code or not test:
        # Keep full output available in artifact; print a bounded portion.
        print(out[-12000:],flush=True)
    save()
    return code

def save():
    (LOG/"results.json").write_text(json.dumps(results,indent=2),encoding="utf8")
    lines=["| Run | Exit code | Test cases | Completed |","|---|---:|---:|---:|"]
    for r in results:
        lines.append(f"| {r['label']} | {r['exit_code']} | {r['running']} | {r['completed']} |")
    details=[f"- {r['label']}: "+d for r in results for d in r["details"] if d.startswith("CI_")]
    Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text("\n".join([f"Target: {TARGET}",*lines,"",*details])+"\n",encoding="utf8")

def strip_manifest(src):
    dst=src.with_name("ci_test_kernel_no_manifest.exe")
    shutil.copy2(src,dst)
    from ctypes import wintypes as w
    k=ctypes.WinDLL("kernel32",use_last_error=True)
    k.LoadLibraryExW.argtypes=[w.LPCWSTR,w.HANDLE,w.DWORD]; k.LoadLibraryExW.restype=w.HMODULE
    k.FreeLibrary.argtypes=[w.HMODULE]
    LANG=ctypes.WINFUNCTYPE(w.BOOL,w.HMODULE,ctypes.c_void_p,ctypes.c_void_p,w.WORD,ctypes.c_ssize_t)
    NAME=ctypes.WINFUNCTYPE(w.BOOL,w.HMODULE,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_ssize_t)
    k.EnumResourceNamesW.argtypes=[w.HMODULE,ctypes.c_void_p,NAME,ctypes.c_ssize_t]
    k.EnumResourceLanguagesW.argtypes=[w.HMODULE,ctypes.c_void_p,ctypes.c_void_p,LANG,ctypes.c_ssize_t]
    k.BeginUpdateResourceW.argtypes=[w.LPCWSTR,w.BOOL]; k.BeginUpdateResourceW.restype=w.HANDLE
    k.UpdateResourceW.argtypes=[w.HANDLE,ctypes.c_void_p,ctypes.c_void_p,w.WORD,ctypes.c_void_p,w.DWORD]
    k.EndUpdateResourceW.argtypes=[w.HANDLE,w.BOOL]
    h=k.LoadLibraryExW(str(dst),None,2)
    if not h: raise ctypes.WinError(ctypes.get_last_error())
    found=[]
    def ident(p):
        return p if p is None or p<=65535 else ctypes.wstring_at(p)
    @LANG
    def langcb(mod,typ,name,lang,param):
        found.append((ident(name),lang)); return True
    @NAME
    def namecb(mod,typ,name,param):
        k.EnumResourceLanguagesW(mod,24,name,langcb,param); return True
    k.EnumResourceNamesW(h,24,namecb,0)
    k.FreeLibrary(h)
    if not found: raise RuntimeError("No manifest resource found")
    u=k.BeginUpdateResourceW(str(dst),False)
    if not u: raise ctypes.WinError(ctypes.get_last_error())
    for name,lang in found:
        buf=ctypes.create_unicode_buffer(name) if isinstance(name,str) else None
        ptr=ctypes.cast(buf,ctypes.c_void_p).value if buf is not None else name
        if not k.UpdateResourceW(u,24,ptr,lang,None,0):
            raise ctypes.WinError(ctypes.get_last_error())
    if not k.EndUpdateResourceW(u,False):
        raise ctypes.WinError(ctypes.get_last_error())
    print("Removed manifest resources:",found,flush=True)
    return dst

def read(p): return Path(p).read_bytes().decode("utf8").replace(chr(13)+chr(10), chr(10))
def write(p,s): Path(p).write_bytes(s.encode("utf8"))

def main():
    if WIN:
        ctypes.windll.kernel32.SetErrorMode(0x0001|0x0002|0x8000)
    else:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    if subprocess.run(["git","cat-file","-e",TARGET+"^{commit}"],stderr=subprocess.DEVNULL).returncode:
        cmd(["git","fetch","--depth=1","origin",TARGET])
    cmd(["git","restore","--source",TARGET,"--worktree","--","src/kernel/bitcoinkernel.cpp","src/script/interpreter.h","src/test/kernel/test_kernel.cpp","src/test/kernel/CMakeLists.txt"])
    diff=git("diff",TARGET,"--","src").decode()
    if diff: raise RuntimeError("Source differs from target")
    print("Testing unchanged source at",TARGET,flush=True)

    c=["cmake","-B","build"]
    if WIN:
        c += ["--preset=windows","-DVCPKG_HOST_TRIPLET=x64-windows-release","-DVCPKG_TARGET_TRIPLET=x64-windows-release",
              "-DVCPKG_MANIFEST_NO_DEFAULT_FEATURES=ON","-DVCPKG_MANIFEST_FEATURES=tests"]
    else:
        c += ["-G","Ninja"]
    c += ["-DCMAKE_BUILD_TYPE=Release","-DBUILD_KERNEL_LIB=ON","-DBUILD_KERNEL_TEST=ON",
          "-DBUILD_BITCOIN_BIN=OFF","-DBUILD_DAEMON=OFF","-DBUILD_CLI=OFF","-DBUILD_TX=OFF",
          "-DBUILD_UTIL=OFF","-DBUILD_TESTS=OFF","-DBUILD_BENCH=OFF","-DBUILD_GUI=OFF",
          "-DENABLE_WALLET=OFF","-DENABLE_IPC=OFF","-DWITH_ZMQ=OFF"]
    if cmd(c,check=False):
        if not WIN: return 1
        cmd(c)
    build()
    original=run("original-"+PR)

    tests=read("src/test/kernel/test_kernel.cpp")
    h=read("src/kernel/bitcoinkernel.h")
    funcs=list(dict.fromkeys(re.findall(r"BITCOINKERNEL_API void (btck_\w+_destroy)\s*\(",h)))
    others=[f for f in funcs if f!="btck_chainstate_manager_destroy"]
    focused=read(".ci-kernel/focused.cpp.in").replace("__OTHER_DESTROYS__","\n".join(f"    {f}(nullptr);" for f in others))
    define="CI_FOCUS_ALL" if PR=="master" else "CI_FOCUS_"+PR
    prefix = "#include <cstddef>" + chr(10) + "extern std::size_t ci_precomputed_copies;" + chr(10) if PR in ("master", "37383") else ""
    write("src/test/kernel/test_kernel.cpp",prefix+tests+"\n#define "+define+"\n"+focused)
    if PR in ("master","37383"):
        p="src/script/interpreter.h"
        s=read(p)
        tag="""inline std::size_t ci_precomputed_copies{0};
struct CIPrecomputedCopyTag {
    CIPrecomputedCopyTag() = default;
    CIPrecomputedCopyTag(const CIPrecomputedCopyTag&) noexcept { ++ci_precomputed_copies; }
    CIPrecomputedCopyTag(CIPrecomputedCopyTag&&) noexcept = default;
    CIPrecomputedCopyTag& operator=(const CIPrecomputedCopyTag&) noexcept = default;
    CIPrecomputedCopyTag& operator=(CIPrecomputedCopyTag&&) noexcept = default;
};

"""
        assert "struct PrecomputedTransactionData\n{" in s
        s=s.replace("struct PrecomputedTransactionData\n{","#include <cstddef>\n"+tag+"struct PrecomputedTransactionData\n{",1)
        needle="    explicit PrecomputedTransactionData(const T& tx);"
        assert needle in s
        s=s.replace(needle,needle+"\n    CIPrecomputedCopyTag ci_copy_tag;",1)
        write(p,s)
    build()

    names=re.findall(r"BOOST_AUTO_TEST_CASE\((ci_focused_(\d+)_\w+)\)",focused)
    for name,n in names:
        if PR in ("master",n):
            run(name,name)
    if WIN and PR in ("master","37385"):
        try:
            stripped=strip_manifest(exe())
            run("no-manifest-ascii","ci_focused_37385_ascii_import",stripped)
            run("no-manifest-unicode","ci_focused_37385_unicode_import",stripped)
        except Exception as e:
            print("Manifest-stripping experiment failed:",repr(e),flush=True)
            results.append({"label":"no-manifest-setup","exit_code":1,"running":None,"entered":0,"completed":0,"details":[repr(e)]})
            save()
    return 1 if original else 0

if __name__=="__main__":
    sys.exit(main())
