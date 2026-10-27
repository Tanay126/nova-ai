import os

# Keep tests away from the real database and trace file. Must run before app imports.
os.environ["DB_PATH"] = ":memory:"
os.environ["TRACES_PATH"] = ""
