# Third-Party Licenses & Notices

YouWav bundles and uses the following open-source software components. Each component remains subject to its respective license terms.

---

## FFmpeg
- **Website:** https://ffmpeg.org/
- **Bundled Build Source:** BtbN FFmpeg-Builds (`win64-lgpl`) - https://github.com/BtbN/FFmpeg-Builds
- **License:** GNU Lesser General Public License (LGPL) version 2.1 or later

FFmpeg is a trademark of Fabrice Bellard. YouWav invokes the standalone `ffmpeg.exe` binary as an external process and does not statically link FFmpeg libraries into YouWav's executable. The LGPL build configuration and corresponding FFmpeg source code are available at https://ffmpeg.org/download.html and https://github.com/BtbN/FFmpeg-Builds.

---

## yt-dlp
- **Website:** https://github.com/yt-dlp/yt-dlp
- **License:** The Unlicense (Public Domain)

This is free and unencumbered software released into the public domain.
Anyone is free to copy, modify, publish, use, compile, sell, or distribute this software, either in source code form or as a compiled binary, for any purpose, commercial or non-commercial, and by any means.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT.

---

## Deno
- **Website:** https://deno.com/ / https://github.com/denoland/deno
- **License:** MIT License

Bundled as a standalone JavaScript runtime (`deno.exe`) used by `yt-dlp` to evaluate extractor scripts without requiring a system-wide JavaScript installation.

---

## CustomTkinter
- **Website:** https://github.com/TomSchimansky/CustomTkinter
- **License:** MIT License

Copyright (c) 2023 Tom Schimansky. Used for the native desktop graphical user interface.

---

## Pillow
- **Website:** https://python-pillow.org/
- **License:** MIT-CMU License

Copyright (c) 1997-2011 by Secret Labs AB; Copyright (c) 1995-2011 by Fredrik Lundh and contributors; Copyright (c) 2010-2026 by Jeffrey A. Clark and contributors.
