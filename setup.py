"""Legacy setuptools entry point for older pip versions."""
from setuptools import find_packages, setup

setup(
    name="macos-roaming-resilience",
    version="0.1.0",
    package_dir={"": "src"},
    packages=find_packages("src"),
    python_requires=">=3.9",
    entry_points={
        "console_scripts": [
            "net-retry-run=macos_roaming_resilience.cli:entry_retry",
            "reconnect-guardian=macos_roaming_resilience.cli:entry_guardian",
            "resume-supervisor=macos_roaming_resilience.cli:entry_resume",
            "lid-nosleep=macos_roaming_resilience.cli:entry_power",
        ]
    },
)
