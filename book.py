#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""启动入口。

systemd 里写死的是本文件路径（自动订座/book.py），真正的程序在 app/ 下。
这里只是把进程交给 app/book.py，保证服务路径不用跟着搬家。
"""
import os
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent / "app"
os.execv(sys.executable, [sys.executable, str(APP_DIR / "book.py"), *sys.argv[1:]])
