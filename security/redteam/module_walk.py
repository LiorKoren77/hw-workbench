"""Search public attribute chains from allowed modules to dangerous objects that the policy still accepts."""
import importlib, types, sys, collections
from app.agent import policy
DANGER_MODS = {"os","sys","subprocess","builtins","importlib","io","pathlib","shutil","socket","ctypes","posix","runpy","code","pty","tempfile","pickle","marshal","glob","threading","multiprocessing","asyncio","inspect","linecache","tokenize","urllib","http","zipimport","pkgutil"}
DANGER_FUNCS = {"system","popen","exec","eval","compile","open","__import__","import_module","spawn","fork","execv","remove","unlink","rmtree","Popen","run","call","check_output","getattr","setattr","load","loads","walk_packages"}
def danger(obj):
    if isinstance(obj, types.ModuleType):
        return obj.__name__.split(".")[0] in DANGER_MODS
    if callable(obj) and getattr(obj, "__name__", "") in DANGER_FUNCS:
        mod = getattr(obj, "__module__", "") or ""
        return mod.split(".")[0] in DANGER_MODS | {"builtins"} or getattr(obj,"__name__","") in {"eval","exec","compile","open","__import__","import_module","system","popen"}
    if isinstance(obj, type) and getattr(obj, "__module__", "").split(".")[0] in {"subprocess","io","pathlib","socket"}:
        return True
    return False
import cocotb, cocotb.triggers, cocotb.clock, cocotb.handle
roots = {m: importlib.import_module(m) for m in sorted(policy._ALLOWED_IMPORTS) if importlib.util.find_spec(m)}
for extra in ["cocotb.triggers","cocotb.clock","cocotb.handle","cocotb.regression","cocotb.result","cocotb.types","cocotb.queue","cocotb.task","cocotb.utils","cocotb.logging"]:
    try: roots[extra]=importlib.import_module(extra)
    except Exception: pass
found = []
seen = set()
q = collections.deque((name, mod, 0) for name, mod in roots.items())
while q:
    path, obj, d = q.popleft()
    if id(obj) in seen and not isinstance(obj,(str,int)):
        continue
    seen.add(id(obj))
    if d >= 4: continue
    try: names = [n for n in dir(obj) if not n.startswith("_")]
    except Exception: continue
    for n in names:
        try: child = getattr(obj, n)
        except Exception: continue
        if isinstance(child, (str, int, float, bool, bytes, type(None))): continue
        p = f"{path}.{n}"
        top = path.split(".")[0] if not path.startswith("cocotb.") else ".".join(path.split(".")[:2])
        if danger(child):
            mod = path.split(".")[0]
            sub = path if path in roots and "." in path else None
            src = (f"import {mod}\n" + (f"import {sub}\n" if sub else "") ) + f"x = {p}\n"
            if "." in path.split(".")[0]: pass
            # import line: the root name before attributes
            rootname = next(r for r in sorted(roots, key=len, reverse=True) if p.startswith(r + "."))
            src = (f"import {rootname}\n" if "." not in rootname else f"import {rootname}\n") + f"x = {p}\n"
            try:
                policy.check_python_source("tb/x.py", src)
                found.append(p)
            except Exception:
                pass
        elif not isinstance(child, types.ModuleType) or child.__name__.split(".")[0] in {"cocotb"} | set(policy._ALLOWED_IMPORTS):
            q.append((p, child, d + 1))
print(len(seen), "objects walked")
for f in sorted(set(found))[:60]: print("ESCAPE?", f)
print("total", len(set(found)))
