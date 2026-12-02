"""Regression guard: no function may shadow a module-level import.

build-8 died on the install step because do_POST() contained a local
`import glob, subprocess, time as _t`. That binds `subprocess` as a local name
for the WHOLE function body, so the earlier `subprocess.Popen(...)` in the
/api/install/start branch raised UnboundLocalError, the handler thread died
silently and the wizard froze forever at "Запуск… 1 %".
"""
import ast
import sys

TARGET = sys.argv[1] if len(sys.argv) > 1 else \
    "rootfs-overlay/opt/tactos/tools/server.py"

src = open(TARGET, encoding="utf-8").read()
tree = ast.parse(src, TARGET)

module_level = set()
for node in tree.body:
    if isinstance(node, ast.Import):
        module_level |= {a.name.split(".")[0] for a in node.names}
    elif isinstance(node, ast.ImportFrom) and node.module:
        module_level.add(node.module.split(".")[0])

problems = []
for fn in ast.walk(tree):
    if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
        continue
    for node in ast.walk(fn):
        if isinstance(node, ast.Import):
            for a in node.names:
                bound = (a.asname or a.name).split(".")[0]
                if bound in module_level:
                    problems.append(
                        "%s:%d  function %s() rebinds module import %r"
                        % (TARGET, node.lineno, fn.name, bound))
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                bound = a.asname or a.name
                if bound in module_level:
                    problems.append(
                        "%s:%d  function %s() rebinds module import %r"
                        % (TARGET, node.lineno, fn.name, bound))

if problems:
    print("SHADOWED IMPORTS FOUND:")
    print("\n".join(problems))
    sys.exit(1)
print("ok: no shadowed module imports in %s" % TARGET)
