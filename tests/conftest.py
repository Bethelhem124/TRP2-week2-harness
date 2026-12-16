import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_tmp = tempfile.mkdtemp()
os.environ["HARNESS_DB"] = os.path.join(_tmp, "test.db")      # tests never touch the real database
os.environ["HARNESS_LOG"] = os.path.join(_tmp, "log.jsonl")   # ...or the real diary
