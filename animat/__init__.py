"""Animat Agent - An LLM-based embodied artificial organism framework"""
import os as _os

# 任何子模块导入 numpy 前先收敛 BLAS/OpenMP 线程缓冲，降低内存紧张时的启动崩溃概率。
for _thread_env in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    _os.environ.setdefault(_thread_env, "1")

__version__ = "0.2.0"
