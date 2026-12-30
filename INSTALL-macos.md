# Installing Voice Review on macOS

**Lightly tested.** One person has installed Voice Review on a Mac with these steps and used it (December
2026). We have no Mac ourselves, so please report what happens.

> **Confidentiality.** Voice Review is made for confidential documents. Your documents, recordings and
> comments never leave your computer: speech recognition and safe mode run on it, and nothing is sent to
> the cloud. The internet is used only during installation, to download two models from Hugging Face.
> **[PRIVACY.md](PRIVACY.md)** lists what is downloaded and from whom (including the Qwen model, by Alibaba
> Cloud, China), how to check the files, how to install without the Qwen model, and every file the app keeps
> on your computer. Give it to your IT or confidentiality officer before installing, if your organization asks.

**You need:**
- Python 3.12 (from python.org or Homebrew: `brew install python@3.12`).
- Xcode command line tools, to compile llama.cpp for safe mode: `xcode-select --install`.
- Brave, Chrome, Chromium or Edge for an app window (Safari works in a normal tab).
- 8 GB of RAM for safe mode, about 5 GB of free disk space, and internet during installation only.

## Install

```
git clone https://github.com/Attinger-D/voice-review.git voice-review
cd voice-review
bash packaging/linux/install.sh
```

The same script as on Linux (see [INSTALL-linux.md](INSTALL-linux.md) for its options). On a Mac it
compiles llama.cpp (a few minutes, using Apple's Metal), and puts models and settings in
`~/Library/Application Support/VoiceReview`. It adds the command `~/.local/bin/voice-review`; there
is no menu entry or Dock icon. Add `~/.local/bin` to your `PATH` if it is not there.

## Update

Close Voice Review. In Terminal, go to the folder you made above (`cd voice-review`), then:

```
git pull
bash packaging/linux/install.sh
```

This is much quicker than the first installation: the speech models, your settings and your reviewed files are
kept. If you downloaded a ZIP from GitHub instead of using `git clone`, download the new ZIP, unzip it, and run the
second command in the new folder.

If you installed with options such as `--no-safe-mode`, give them again.

## Use

```
voice-review paper.pdf
```

The first time, macOS asks whether the browser may use the microphone: allow it.
