"""Import first in a test module: sends bootsmith's saved history (event log,
console history, deploy records) to a throwaway directory instead of
~/.bootsmith/state."""
import atexit
import shutil
import tempfile

from bootsmith import store

_dir = tempfile.mkdtemp(prefix="bootsmith-test-state-")
store.set_state_dir(_dir)
atexit.register(shutil.rmtree, _dir, True)
