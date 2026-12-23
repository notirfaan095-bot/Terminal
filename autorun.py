import ast, os, sys, subprocess, importlib.util

# import name -> pip package name, where they differ
NAMES = {"cv2": "opencv-python-headless", "PIL": "pillow", "bs4": "beautifulsoup4",
         "sklearn": "scikit-learn", "yaml": "pyyaml", "dotenv": "python-dotenv",
         "telegram": "python-telegram-bot", "telebot": "pyTelegramBotAPI",
         "discord": "discord.py", "Crypto": "pycryptodome", "docx": "python-docx",
         "fitz": "pymupdf", "serial": "pyserial", "dateutil": "python-dateutil"}

def imports(path, seen):
    if path in seen:
        return set()
    seen.add(path)
    try:
        with open(path, "rb") as f:
            tree = ast.parse(f.read())
    except (OSError, SyntaxError, ValueError):
        return set()  # python itself will report the error
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            mods = [node.module]
        else:
            continue
        for m in (x.split(".")[0] for x in mods):
            base = os.path.join(os.path.dirname(path), m)
            if os.path.isfile(base + ".py"):
                found |= imports(base + ".py", seen)
            elif not os.path.isdir(base):
                found.add(m)
    return found

script = os.path.abspath(sys.argv[1])
pip = [sys.executable, "-m", "pip", "install"]
req = os.path.join(os.path.dirname(script), "requirements.txt")
if os.path.isfile(req):
    print("[auto] installing from requirements.txt", flush=True)
    subprocess.call(pip + ["-r", req])
else:
    for m in sorted(imports(script, set())):
        if m not in sys.stdlib_module_names and importlib.util.find_spec(m) is None:
            pkg = NAMES.get(m, m)
            print(f"[auto] installing {pkg}", flush=True)
            if subprocess.call(pip + [pkg]):
                print(f"[auto] could not install {pkg}", flush=True)
os.execv(sys.executable, [sys.executable] + sys.argv[1:])
