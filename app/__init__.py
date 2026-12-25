"""The NBO platform."""
import os

# The comparison of answers (services/similarity.py) multiplies large matrices in a process that
# also serves pages: it may take one core, not all. Read when numpy is first imported, which
# other libraries do too, so it is set here.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
