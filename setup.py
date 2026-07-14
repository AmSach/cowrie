from setuptools import setup, find_packages

setup(
    name="cowrie",
    version="0.1.0",
    py_modules=["cowrie"],
    description="Zero-dep process crash-watcher: run any command, get a JSON crash report.",
    long_description=open("README.md").read(),
    long_description_content_type="text/markdown",
    author="Aman Sachan",
    author_email="amansachan92905@gmail.com",
    url="https://github.com/AmSach/cowrie",
    license="MIT",
    classifiers=[
        "Development Status :: 4 - Beta",
        "Environment :: Console",
        "Intended Audience :: System Administrators",
        "License :: OSI Approved :: MIT License",
        "Operating System :: POSIX :: Linux",
        "Operating System :: MacOS",
        "Programming Language :: Python :: 3",
        "Topic :: System :: Monitoring",
    ],
    python_requires=">=3.8",
    entry_points={
        "console_scripts": [
            "cowrie=cowrie:main",
        ],
    },
)
