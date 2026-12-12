from os import path

from setuptools import setup

this_directory = path.abspath(path.dirname(__file__))
with open(path.join(this_directory, "README.md"), encoding="utf-8") as f:
    long_description = f.read()
with open(path.join(this_directory, "requirements.txt"), encoding="utf-8") as f:
    install_requires = [
        line.strip() for line in f if line.strip() and not line.lstrip().startswith("#")
    ]

setup(
    name="Emojirades Onboarding",
    version="0.1.0",
    description="Emojirades Onboarding",
    long_description=long_description,
    long_description_content_type="text/markdown",
    url="https://github.com/emojirades/emojirades-onboarding",
    classifiers=[
        "Development Status :: 4 - Beta",
        "License :: OSI Approved :: GNU Affero General Public License v3",
        "Operating System :: POSIX :: Linux",
        "Programming Language :: Python :: 3.15",
    ],
    keywords="slack slackbot emojirades plusplus game",
    py_modules=["handler"],
    package_dir={"": "src"},
    install_requires=install_requires,
    python_requires=">=3.15,<3.16",  # Only Python 3.15.x is supported
    extras_require={
        "test": ["boto3", "pytest", "black", "ruff"],
    },
    entry_points={
        "console_scripts": [
            "emojirades-onboarding=handler:main",
        ],
    },
    author="The Emojirades Team",
    author_email="support@emojirades.io",
)
