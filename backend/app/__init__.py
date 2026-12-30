"""Document ETL and citation-verified Q&A backend."""

import os
import sys

# PyMuPDF and ONNX Runtime need the Visual C++ runtime. The msvc-runtime package puts the
# DLLs in the environment's Scripts folder, which Python does not search by default.
if sys.platform == "win32":
    _scripts = os.path.join(sys.prefix, "Scripts")
    if os.path.exists(os.path.join(_scripts, "msvcp140.dll")):
        os.add_dll_directory(_scripts)
