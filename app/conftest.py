import os

# Importing app.main reads the settings, which need a key. No test calls the API with it.
os.environ.setdefault("ANTHROPIC_API_KEY", "not-a-real-key")
