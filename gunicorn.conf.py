# Read by gunicorn automatically (Render's start command is just `gunicorn app:app`).
# One worker, because a book in progress lives in that process; 8 threads, so progress checks, a print quote and the
# printer downloading files can all be answered at once (with gunicorn's default of 1 thread, a slow printer quote
# froze every other page); 180 s so a print order (build the files, then hand them to Lulu) is never cut off.
workers = 1
worker_class = "gthread"
threads = 8
timeout = 180
