"""Import names checked by the isolated Python runtime probe."""

# Absence from a positive probe result is meaningful only for this finite set.
PYTHON_PROBE_CANDIDATES = (
    "numpy",
    "pandas",
    "scipy",
    "sklearn",
    "statsmodels",
    "matplotlib",
    "networkx",
    "sympy",
    "torch",
)
