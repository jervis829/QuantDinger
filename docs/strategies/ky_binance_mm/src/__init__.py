import warnings
try:
    warnings.filterwarnings("ignore", message=".*OpenSSL.*")
except Exception:
    pass
