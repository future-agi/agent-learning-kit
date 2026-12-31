#!/usr/bin/env python3
"""Mint and optionally seal the CC0-1.0 Future AGI LaTeX-OCR fixture corpus (200 train / 40 test).

All 240 mathematical LaTeX expressions in this script are original / standard mathematical
identities authored and dedicated under CC0-1.0, spanning 10 domains (20 train + 4 test each):
algebra, calculus, matrices, probability, physics, logic, set_theory, series, trigonometry, geometry.

Renderers (zero new dependencies):
* ``auto`` (default): uses headless Chromium + local KaTeX (``chromium``) whenever both are
  available, falling back to ``pillow`` plain-text rendering unless ``--require-typeset`` is set
  (explicitly recording ``typeset_math`` and ``plain_text_fallback`` in output metadata).
* ``chromium``: headless Chromium (``/usr/local/bin/alk-chromium`` or ``ALK_CHROMIUM_BIN``) with
  KaTeX for publication-grade typeset equation PNGs inside the E2B hosted image.
* ``pillow``: fast, deterministic offline Pillow RGB PNG plain-text fallback suitable for CI/unit
  tests and local fixture generation without Chromium/KaTeX.

Usage:
    python scripts/mint_latex_fixture.py --out dist/latex_ocr_fixture --seal
    python scripts/mint_latex_fixture.py --out dist/latex_ocr_fixture --renderer pillow --seal
    python scripts/mint_latex_fixture.py --out dist/latex_ocr_fixture --renderer chromium --katex-dir /opt/katex --require-typeset --seal
"""

from __future__ import annotations

import argparse
import html
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

# ---------------------------------------------------------------------------
# 240 CC0-1.0 mathematical LaTeX expressions (10 domains x [20 train, 4 test])
# ---------------------------------------------------------------------------

_DOMAIN_EXPRESSIONS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "algebra": (
        # 20 train
        (
            r"x^2 + 2x + 1 = (x + 1)^2",
            r"a^2 - b^2 = (a - b)(a + b)",
            r"x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}",
            r"(a + b)^3 = a^3 + 3a^2 b + 3a b^2 + b^3",
            r"a^3 - b^3 = (a - b)(a^2 + ab + b^2)",
            r"(x + y)^n = \sum_{k=0}^{n} \binom{n}{k} x^{n-k} y^k",
            r"\frac{1}{x - 1} + \frac{1}{x + 1} = \frac{2x}{x^2 - 1}",
            r"\sqrt{a \cdot b} = \sqrt{a}\,\sqrt{b}",
            r"\log_b(xy) = \log_b x + \log_b y",
            r"\log_b\left(\frac{x}{y}\right) = \log_b x - \log_b y",
            r"\log_b(x^r) = r \log_b x",
            r"\log_a x = \frac{\ln x}{\ln a}",
            r"|x + y| \le |x| + |y|",
            r"\frac{a + b}{2} \ge \sqrt{ab}",
            r"x_1 + x_2 = -\frac{b}{a}, \quad x_1 x_2 = \frac{c}{a}",
            r"P(x) = \sum_{k=0}^{d} c_k x^k",
            r"(1 + x)(1 - x + x^2 - x^3) = 1 - x^4",
            r"\frac{x^3 - 8}{x - 2} = x^2 + 2x + 4",
            r"2^{x+1} = 16 \implies x = 3",
            r"\sqrt{x^2 + y^2} \le |x| + |y|",
        ),
        # 4 test
        (
            r"(a - b)^3 = a^3 - 3a^2 b + 3a b^2 - b^3",
            r"a^3 + b^3 = (a + b)(a^2 - ab + b^2)",
            r"\left(\frac{a}{b}\right)^{-n} = \left(\frac{b}{a}\right)^n",
            r"\frac{1}{a} + \frac{1}{b} = \frac{a + b}{ab}",
        ),
    ),
    "calculus": (
        # 20 train
        (
            r"\frac{d}{dx}(x^n) = n x^{n-1}",
            r"\frac{d}{dx}(e^{kx}) = k e^{kx}",
            r"\frac{d}{dx}(\ln x) = \frac{1}{x}",
            r"\frac{d}{dx}(f(x)g(x)) = f'(x)g(x) + f(x)g'(x)",
            r"\frac{d}{dx}\left(\frac{f(x)}{g(x)}\right) = \frac{f'(x)g(x) - f(x)g'(x)}{g(x)^2}",
            r"\frac{d}{dx} f(g(x)) = f'(g(x))\,g'(x)",
            r"\int x^n \, dx = \frac{x^{n+1}}{n+1} + C",
            r"\int \frac{1}{x} \, dx = \ln|x| + C",
            r"\int u \, dv = uv - \int v \, du",
            r"\int_a^b f'(x) \, dx = f(b) - f(a)",
            r"\lim_{x \to 0} \frac{\sin x}{x} = 1",
            r"\lim_{n \to \infty} \left(1 + \frac{1}{n}\right)^n = e",
            r"\lim_{h \to 0} \frac{f(x + h) - f(x)}{h} = f'(x)",
            r"\nabla f = \left(\frac{\partial f}{\partial x}, \frac{\partial f}{\partial y}, \frac{\partial f}{\partial z}\right)",
            r"\nabla^2 u = \frac{\partial^2 u}{\partial x^2} + \frac{\partial^2 u}{\partial y^2}",
            r"\int_{-\infty}^{\infty} e^{-x^2} \, dx = \sqrt{\pi}",
            r"\int_0^{\infty} x^{s-1} e^{-x} \, dx = \Gamma(s)",
            r"\frac{\partial^2 f}{\partial x \partial y} = \frac{\partial^2 f}{\partial y \partial x}",
            r"\oint_{\partial D} (P \, dx + Q \, dy) = \iint_D \left(\frac{\partial Q}{\partial x} - \frac{\partial P}{\partial y}\right) dA",
            r"\int_0^1 x^2 \, dx = \frac{1}{3}",
        ),
        # 4 test
        (
            r"\frac{d}{dx}(\arctan x) = \frac{1}{1 + x^2}",
            r"\int_0^{\pi} \sin x \, dx = 2",
            r"\lim_{x \to 0} \frac{e^x - 1}{x} = 1",
            r"\iiint_V (\nabla \cdot \mathbf{F}) \, dV = \iint_{\partial V} \mathbf{F} \cdot d\mathbf{S}",
        ),
    ),
    "matrices": (
        # 20 train
        (
            r"A = \begin{pmatrix} a & b \\ c & d \end{pmatrix}",
            r"\det\begin{pmatrix} a & b \\ c & d \end{pmatrix} = ad - bc",
            r"A^{-1} = \frac{1}{ad - bc} \begin{pmatrix} d & -b \\ -c & a \end{pmatrix}",
            r"I_2 = \begin{bmatrix} 1 & 0 \\ 0 & 1 \end{bmatrix}",
            r"(AB)^T = B^T A^T",
            r"(AB)^{-1} = B^{-1} A^{-1}",
            r"A \mathbf{v} = \lambda \mathbf{v}",
            r"\det(A - \lambda I) = 0",
            r"\operatorname{tr}(A) = \sum_{i=1}^{n} a_{ii}",
            r"\operatorname{tr}(AB) = \operatorname{tr}(BA)",
            r"A = U \Sigma V^T",
            r"\|A\|_F = \sqrt{\sum_{i=1}^{m} \sum_{j=1}^{n} |a_{ij}|^2}",
            r"Q^T Q = I",
            r"\langle \mathbf{u}, \mathbf{v} \rangle = \sum_{i=1}^{n} u_i v_i",
            r"\|\mathbf{u} + \mathbf{v}\|_2^2 = \|\mathbf{u}\|_2^2 + 2\mathbf{u}^T\mathbf{v} + \|\mathbf{v}\|_2^2",
            r"P = A(A^T A)^{-1} A^T",
            r"\operatorname{rank}(A) + \operatorname{nullity}(A) = n",
            r"\begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix} \begin{pmatrix} x \\ y \end{pmatrix} = \begin{pmatrix} x + 2y \\ 3x + 4y \end{pmatrix}",
            r"R(\theta) = \begin{pmatrix} \cos\theta & -\sin\theta \\ \sin\theta & \cos\theta \end{pmatrix}",
            r"A = Q \Lambda Q^T",
        ),
        # 4 test
        (
            r"\begin{vmatrix} 1 & 0 & 0 \\ 0 & 2 & 0 \\ 0 & 0 & 3 \end{vmatrix} = 6",
            r"\det(AB) = \det(A)\det(B)",
            r"\hat{\mathbf{x}} = (A^T A)^{-1} A^T \mathbf{b}",
            r"|\langle \mathbf{u}, \mathbf{v} \rangle| \le \|\mathbf{u}\|_2 \|\mathbf{v}\|_2",
        ),
    ),
    "probability": (
        # 20 train
        (
            r"P(A \mid B) = \frac{P(B \mid A) P(A)}{P(B)}",
            r"P(A \cup B) = P(A) + P(B) - P(A \cap B)",
            r"E[aX + bY] = a E[X] + b E[Y]",
            r"\operatorname{Var}(X) = E[X^2] - (E[X])^2",
            r"\operatorname{Cov}(X, Y) = E[(X - \mu_X)(Y - \mu_Y)]",
            r"\operatorname{Var}(X + Y) = \operatorname{Var}(X) + \operatorname{Var}(Y) + 2\operatorname{Cov}(X, Y)",
            r"f(x) = \frac{1}{\sigma\sqrt{2\pi}} \exp\left(-\frac{(x - \mu)^2}{2\sigma^2}\right)",
            r"P(X = k) = \binom{n}{k} p^k (1 - p)^{n - k}",
            r"P(X = k) = \frac{\lambda^k e^{-\lambda}}{k!}",
            r"f(x; \lambda) = \lambda e^{-\lambda x}",
            r"P(X \ge a) \le \frac{E[X]}{a}",
            r"P(|X - \mu| \ge k\sigma) \le \frac{1}{k^2}",
            r"H(X) = -\sum_{x} p(x) \log_2 p(x)",
            r"D_{\mathrm{KL}}(P \parallel Q) = \sum_{x} P(x) \log \frac{P(x)}{Q(x)}",
            r"I(X; Y) = H(X) - H(X \mid Y)",
            r"\rho_{X,Y} = \frac{\operatorname{Cov}(X, Y)}{\sigma_X \sigma_Y}",
            r"M_X(t) = E[e^{tX}]",
            r"\bar{X}_n = \frac{1}{n} \sum_{i=1}^{n} X_i",
            r"Z = \frac{\bar{X}_n - \mu}{\sigma / \sqrt{n}}",
            r"\hat{\theta}_{\mathrm{MLE}} = \arg\max_{\theta} \sum_{i=1}^{n} \log p(x_i \mid \theta)",
        ),
        # 4 test
        (
            r"E[X] = E[E[X \mid Y]]",
            r"\operatorname{Var}(X) = E[\operatorname{Var}(X \mid Y)] + \operatorname{Var}(E[X \mid Y])",
            r"P(A) = \sum_{i=1}^{n} P(A \mid B_i) P(B_i)",
            r"\varphi_X(t) = E[e^{itX}]",
        ),
    ),
    "physics": (
        # 20 train
        (
            r"F = m a",
            r"E = m c^2",
            r"E^2 = (p c)^2 + (m c^2)^2",
            r"\gamma = \frac{1}{\sqrt{1 - v^2 / c^2}}",
            r"F = G \frac{m_1 m_2}{r^2}",
            r"\nabla \cdot \mathbf{E} = \frac{\rho}{\varepsilon_0}",
            r"\nabla \cdot \mathbf{B} = 0",
            r"\nabla \times \mathbf{E} = -\frac{\partial \mathbf{B}}{\partial t}",
            r"\nabla \times \mathbf{B} = \mu_0 \mathbf{J} + \mu_0 \varepsilon_0 \frac{\partial \mathbf{E}}{\partial t}",
            r"i \hbar \frac{\partial \psi}{\partial t} = \hat{H} \psi",
            r"\Delta x \, \Delta p \ge \frac{\hbar}{2}",
            r"P V = n R T",
            r"S = k_B \ln \Omega",
            r"dU = T \, dS - P \, dV",
            r"L = T - V",
            r"\frac{d}{dt}\left(\frac{\partial L}{\partial \dot{q}_i}\right) - \frac{\partial L}{\partial q_i} = 0",
            r"K = \frac{1}{2} m v^2",
            r"T = 2\pi \sqrt{\frac{l}{g}}",
            r"\lambda = \frac{h}{p}",
            r"P = \sigma A T^4",
        ),
        # 4 test
        (
            r"\mathbf{F} = q(\mathbf{E} + \mathbf{v} \times \mathbf{B})",
            r"\frac{\partial^2 u}{\partial t^2} = c^2 \nabla^2 u",
            r"\eta = 1 - \frac{T_C}{T_H}",
            r"G_{\mu\nu} + \Lambda g_{\mu\nu} = \frac{8\pi G}{c^4} T_{\mu\nu}",
        ),
    ),
    "logic": (
        # 20 train
        (
            r"\neg(P \land Q) \equiv (\neg P) \lor (\neg Q)",
            r"\neg(P \lor Q) \equiv (\neg P) \land (\neg Q)",
            r"(P \implies Q) \equiv (\neg P \lor Q)",
            r"(P \implies Q) \equiv (\neg Q \implies \neg P)",
            r"P \lor \neg P \equiv \top",
            r"P \land \neg P \equiv \bot",
            r"((P \implies Q) \land P) \implies Q",
            r"((P \implies Q) \land \neg Q) \implies \neg P",
            r"((P \implies Q) \land (Q \implies R)) \implies (P \implies R)",
            r"P \land (Q \lor R) \equiv (P \land Q) \lor (P \land R)",
            r"P \lor (Q \land R) \equiv (P \lor Q) \land (P \lor R)",
            r"\neg \forall x \, P(x) \equiv \exists x \, \neg P(x)",
            r"\neg \exists x \, P(x) \equiv \forall x \, \neg P(x)",
            r"\forall x \, (P(x) \land Q(x)) \equiv (\forall x \, P(x)) \land (\forall x \, Q(x))",
            r"\exists x \, (P(x) \lor Q(x)) \equiv (\exists x \, P(x)) \lor (\exists x \, Q(x))",
            r"\Gamma \vdash \varphi \implies \Gamma \models \varphi",
            r"(P \iff Q) \equiv (P \implies Q) \land (Q \implies P)",
            r"\neg \neg P \equiv P",
            r"(P \oplus Q) \equiv (P \lor Q) \land \neg(P \land Q)",
            r"\forall x \, \exists y \, (x < y)",
        ),
        # 4 test
        (
            r"P \implies (Q \implies P)",
            r"((P \lor Q) \land \neg P) \implies Q",
            r"\exists x \, \forall y \, R(x, y) \implies \forall y \, \exists x \, R(x, y)",
            r"\neg(P \implies Q) \equiv P \land \neg Q",
        ),
    ),
    "set_theory": (
        # 20 train
        (
            r"A \cup B = \{x \mid x \in A \lor x \in B\}",
            r"A \cap B = \{x \mid x \in A \land x \in B\}",
            r"A \setminus B = \{x \in A \mid x \notin B\}",
            r"(A \cup B)^c = A^c \cap B^c",
            r"(A \cap B)^c = A^c \cup B^c",
            r"A \cap (B \cup C) = (A \cap B) \cup (A \cap C)",
            r"A \cup (B \cap C) = (A \cup B) \cap (A \cup C)",
            r"A \triangle B = (A \setminus B) \cup (B \setminus A)",
            r"|\mathcal{P}(A)| = 2^{|A|}",
            r"|A \cup B| = |A| + |B| - |A \cap B|",
            r"|A \times B| = |A| \cdot |B|",
            r"A \subseteq B \iff \forall x \, (x \in A \implies x \in B)",
            r"A = B \iff (A \subseteq B \land B \subseteq A)",
            r"\emptyset \subseteq A",
            r"A \times (B \cup C) = (A \times B) \cup (A \times C)",
            r"f^{-1}(A \cup B) = f^{-1}(A) \cup f^{-1}(B)",
            r"f^{-1}(A \cap B) = f^{-1}(A) \cap f^{-1}(B)",
            r"\left(\bigcup_{i \in I} A_i\right)^c = \bigcap_{i \in I} A_i^c",
            r"\left(\bigcap_{i \in I} A_i\right)^c = \bigcup_{i \in I} A_i^c",
            r"|\mathbb{N}| = \aleph_0 < 2^{\aleph_0} = |\mathbb{R}|",
        ),
        # 4 test
        (
            r"A \setminus (B \cup C) = (A \setminus B) \cap (A \setminus C)",
            r"f(A \cup B) = f(A) \cup f(B)",
            r"|A \cup B \cup C| = |A| + |B| + |C| - |A \cap B| - |B \cap C| - |A \cap C| + |A \cap B \cap C|",
            r"A \subseteq B \implies \mathcal{P}(A) \subseteq \mathcal{P}(B)",
        ),
    ),
    "series": (
        # 20 train
        (
            r"\sum_{k=1}^{n} k = \frac{n(n + 1)}{2}",
            r"\sum_{k=1}^{n} k^2 = \frac{n(n + 1)(2n + 1)}{6}",
            r"\sum_{k=1}^{n} k^3 = \left(\frac{n(n + 1)}{2}\right)^2",
            r"\sum_{k=0}^{n} r^k = \frac{1 - r^{n+1}}{1 - r}",
            r"\sum_{k=0}^{\infty} r^k = \frac{1}{1 - r}",
            r"e^x = \sum_{n=0}^{\infty} \frac{x^n}{n!}",
            r"\sin x = \sum_{n=0}^{\infty} \frac{(-1)^n x^{2n+1}}{(2n+1)!}",
            r"\cos x = \sum_{n=0}^{\infty} \frac{(-1)^n x^{2n}}{(2n)!}",
            r"\ln(1 + x) = \sum_{n=1}^{\infty} \frac{(-1)^{n-1} x^n}{n}",
            r"\arctan x = \sum_{n=0}^{\infty} \frac{(-1)^n x^{2n+1}}{2n + 1}",
            r"\sum_{n=1}^{\infty} \frac{1}{n^2} = \frac{\pi^2}{6}",
            r"\sum_{n=1}^{\infty} \frac{(-1)^{n-1}}{n} = \ln 2",
            r"H_n = \sum_{k=1}^{n} \frac{1}{k}",
            r"\sum_{k=1}^{n} \frac{1}{k(k+1)} = 1 - \frac{1}{n + 1}",
            r"\zeta(s) = \sum_{n=1}^{\infty} \frac{1}{n^s}",
            r"\zeta(s) = \prod_{p} \frac{1}{1 - p^{-s}}",
            r"f(x) = \sum_{n=0}^{\infty} \frac{f^{(n)}(a)}{n!} (x - a)^n",
            r"\sum_{k=0}^{n} \binom{n}{k} = 2^n",
            r"\sum_{k=0}^{n} (-1)^k \binom{n}{k} = 0",
            r"F_{n} = F_{n-1} + F_{n-2}",
        ),
        # 4 test
        (
            r"\frac{1}{(1 - x)^2} = \sum_{n=0}^{\infty} (n + 1) x^n",
            r"\sum_{n=1}^{\infty} \frac{1}{n^4} = \frac{\pi^4}{90}",
            r"\sinh x = \sum_{n=0}^{\infty} \frac{x^{2n+1}}{(2n+1)!}",
            r"\prod_{k=1}^{n} k = n!",
        ),
    ),
    "trigonometry": (
        # 20 train
        (
            r"\sin^2 \theta + \cos^2 \theta = 1",
            r"1 + \tan^2 \theta = \sec^2 \theta",
            r"1 + \cot^2 \theta = \csc^2 \theta",
            r"\sin(\alpha + \beta) = \sin\alpha\cos\beta + \cos\alpha\sin\beta",
            r"\sin(\alpha - \beta) = \sin\alpha\cos\beta - \cos\alpha\sin\beta",
            r"\cos(\alpha + \beta) = \cos\alpha\cos\beta - \sin\alpha\sin\beta",
            r"\cos(\alpha - \beta) = \cos\alpha\cos\beta + \sin\alpha\sin\beta",
            r"\tan(\alpha + \beta) = \frac{\tan\alpha + \tan\beta}{1 - \tan\alpha\tan\beta}",
            r"\sin(2\theta) = 2\sin\theta\cos\theta",
            r"\cos(2\theta) = \cos^2\theta - \sin^2\theta",
            r"\sin^2\theta = \frac{1 - \cos(2\theta)}{2}",
            r"\cos^2\theta = \frac{1 + \cos(2\theta)}{2}",
            r"e^{i\theta} = \cos\theta + i\sin\theta",
            r"(\cos\theta + i\sin\theta)^n = \cos(n\theta) + i\sin(n\theta)",
            r"\frac{a}{\sin A} = \frac{b}{\sin B} = \frac{c}{\sin C}",
            r"c^2 = a^2 + b^2 - 2ab\cos C",
            r"\cosh^2 x - \sinh^2 x = 1",
            r"\sinh x = \frac{e^x - e^{-x}}{2}",
            r"\cosh x = \frac{e^x + e^{-x}}{2}",
            r"\sin\theta = \frac{e^{i\theta} - e^{-i\theta}}{2i}",
        ),
        # 4 test
        (
            r"\cos\theta = \frac{e^{i\theta} + e^{-i\theta}}{2}",
            r"\tan(2\theta) = \frac{2\tan\theta}{1 - \tan^2\theta}",
            r"\sin\alpha + \sin\beta = 2\sin\left(\frac{\alpha+\beta}{2}\right)\cos\left(\frac{\alpha-\beta}{2}\right)",
            r"\tanh x = \frac{\sinh x}{\cosh x}",
        ),
    ),
    "geometry": (
        # 20 train
        (
            r"d = \sqrt{(x_2 - x_1)^2 + (y_2 - y_1)^2}",
            r"(x - h)^2 + (y - k)^2 = r^2",
            r"\frac{x^2}{a^2} + \frac{y^2}{b^2} = 1",
            r"\frac{x^2}{a^2} - \frac{y^2}{b^2} = 1",
            r"A = \pi r^2",
            r"C = 2\pi r",
            r"V = \frac{4}{3} \pi r^3",
            r"S = 4\pi r^2",
            r"V = \frac{1}{3} \pi r^2 h",
            r"a^2 + b^2 = c^2",
            r"A = \sqrt{s(s - a)(s - b)(s - c)}",
            r"\mathbf{u} \cdot \mathbf{v} = \|\mathbf{u}\|\,\|\mathbf{v}\|\cos\theta",
            r"\|\mathbf{u} \times \mathbf{v}\| = \|\mathbf{u}\|\,\|\mathbf{v}\|\sin\theta",
            r"d(P, L) = \frac{|ax_0 + by_0 + c|}{\sqrt{a^2 + b^2}}",
            r"x = r\cos\theta, \quad y = r\sin\theta",
            r"x = \rho\sin\phi\cos\theta, \quad y = \rho\sin\phi\sin\theta, \quad z = \rho\cos\phi",
            r"\kappa = \frac{|x' y'' - y' x''|}{(x'^2 + y'^2)^{3/2}}",
            r"L = \int_a^b \sqrt{1 + (f'(x))^2} \, dx",
            r"V - E + F = 2",
            r"A_{\text{trap}} = \frac{b_1 + b_2}{2} h",
        ),
        # 4 test
        (
            r"M = \left(\frac{x_1 + x_2}{2}, \frac{y_1 + y_2}{2}\right)",
            r"V_{\text{cyl}} = \pi r^2 h",
            r"d(P, \Pi) = \frac{|ax_0 + by_0 + cz_0 + d|}{\sqrt{a^2 + b^2 + c^2}}",
            r"A_{\text{sector}} = \frac{1}{2} r^2 \theta",
        ),
    ),
}


@dataclass(frozen=True)
class FixtureEntry:
    """One CC0-1.0 LaTeX OCR fixture task."""

    id: str
    row_key: str
    split: Literal["train", "test"]
    domain: str
    text: str


def _build_fixture_entries() -> tuple[FixtureEntry, ...]:
    entries: list[FixtureEntry] = []
    train_idx = 0
    test_idx = 0
    for domain, (train_exprs, test_exprs) in _DOMAIN_EXPRESSIONS.items():
        for expr in train_exprs:
            item_id = f"latex-train-{train_idx:04d}"
            entries.append(
                FixtureEntry(
                    id=item_id,
                    row_key=f"train:{domain}:{item_id}",
                    split="train",
                    domain=domain,
                    text=expr,
                )
            )
            train_idx += 1
        for expr in test_exprs:
            item_id = f"latex-test-{test_idx:04d}"
            entries.append(
                FixtureEntry(
                    id=item_id,
                    row_key=f"test:{domain}:{item_id}",
                    split="test",
                    domain=domain,
                    text=expr,
                )
            )
            test_idx += 1
    return tuple(entries)


FIXTURE_ENTRIES: tuple[FixtureEntry, ...] = _build_fixture_entries()
DOMAINS: tuple[str, ...] = tuple(_DOMAIN_EXPRESSIONS.keys())


def get_fixture_entries() -> list[dict[str, str]]:
    """Return all 240 CC0 fixture entries as plain dicts."""
    return [
        {
            "id": e.id,
            "row_key": e.row_key,
            "split": e.split,
            "domain": e.domain,
            "text": e.text,
        }
        for e in FIXTURE_ENTRIES
    ]


def render_expression_pillow(
    latex: str,
    *,
    padding: int = 20,
    min_width: int = 240,
    min_height: int = 72,
) -> bytes:
    """Render a LaTeX expression deterministically to lossless RGB PNG bytes via Pillow."""
    from PIL import Image, ImageDraw, ImageFont

    font = ImageFont.load_default()
    probe = Image.new("RGB", (1, 1), "white")
    draw_probe = ImageDraw.Draw(probe)
    bbox = draw_probe.textbbox((0, 0), latex, font=font)
    text_w = max(1, int(bbox[2] - bbox[0]))
    text_h = max(1, int(bbox[3] - bbox[1]))

    width = max(min_width, text_w + 2 * padding)
    height = max(min_height, text_h + 2 * padding)
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    x = (width - text_w) // 2 - int(bbox[0])
    y = (height - text_h) // 2 - int(bbox[1])
    draw.text((x, y), latex, fill="black", font=font)

    buf = io.BytesIO()
    image.save(buf, format="PNG", optimize=False)
    return buf.getvalue()


def _find_chromium_binary(explicit: str | None = None) -> str:
    candidates = [
        explicit,
        os.environ.get("ALK_CHROMIUM_BIN"),
        "/usr/local/bin/alk-chromium",
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        shutil.which("google-chrome"),
    ]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return str(cand)
    raise RuntimeError(
        "Chromium binary not found. Pass --chromium-bin, set ALK_CHROMIUM_BIN, "
        "or use --renderer pillow for offline rendering."
    )


def _find_katex_dir(explicit: Path | None = None) -> Path | None:
    env_dir = os.environ.get("ALK_KATEX_DIR")
    candidates = [
        explicit,
        Path(env_dir) if env_dir else None,
        Path("/opt/katex"),
        Path("/usr/share/katex"),
        Path("/usr/local/share/katex"),
    ]
    for cand in candidates:
        if cand and (cand / "katex.min.js").is_file() and (cand / "katex.min.css").is_file():
            return cand.resolve()
    return None


def chromium_katex_available(
    *,
    chromium_bin: str | None = None,
    katex_dir: Path | None = None,
) -> tuple[str | None, Path | None]:
    """Return ``(chromium_path, katex_dir)`` if headless Chromium and local KaTeX exist."""
    resolved_bin: str | None = None
    try:
        resolved_bin = _find_chromium_binary(chromium_bin)
    except RuntimeError:
        resolved_bin = None
    resolved_katex = _find_katex_dir(katex_dir)
    return resolved_bin, resolved_katex


def _build_katex_html(latex: str, *, katex_dir: Path | None) -> str:
    escaped_js = json.dumps(latex)
    escaped_html = html.escape(latex)
    if katex_dir is not None:
        css_uri = (katex_dir / "katex.min.css").as_uri()
        js_uri = (katex_dir / "katex.min.js").as_uri()
        head_assets = (
            f'<link rel="stylesheet" href="{css_uri}">\n'
            f'<script src="{js_uri}"></script>\n'
        )
        render_script = (
            "<script>"
            f"katex.render({escaped_js}, document.getElementById('eq'), "
            "{displayMode: true, throwOnError: false});"
            "</script>"
        )
        body = f'<div id="eq"></div>{render_script}'
    else:
        head_assets = ""
        body = f'<div id="eq" class="fallback">{escaped_html}</div>'
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"{head_assets}"
        "<style>"
        "html,body{margin:0;padding:0;background:#fff;color:#000;"
        "display:flex;align-items:center;justify-content:center;width:100%;height:100%;}"
        "#eq{font-size:28px;padding:16px 24px;}"
        ".fallback{font-family:serif;font-size:22px;white-space:nowrap;}"
        "</style></head>"
        f"<body>{body}</body></html>"
    )


def render_expression_chromium(
    latex: str,
    *,
    chromium_bin: str | None = None,
    katex_dir: Path | None = None,
    require_katex: bool = False,
    width: int = 768,
    height: int = 160,
    timeout_s: float = 30.0,
) -> bytes:
    """Render a LaTeX expression to RGB PNG bytes using headless Chromium (+ local KaTeX)."""
    binary = _find_chromium_binary(chromium_bin)
    resolved_katex = _find_katex_dir(katex_dir)
    if require_katex and resolved_katex is None:
        raise RuntimeError(
            "latex_katex_missing: local KaTeX dist (katex.min.js + katex.min.css) is required "
            "for typeset math rendering (set ALK_KATEX_DIR or pass --katex-dir)."
        )
    page_html = _build_katex_html(latex, katex_dir=resolved_katex)

    with tempfile.TemporaryDirectory(prefix="alk-latex-render-") as td:
        td_path = Path(td)
        html_path = td_path / "eq.html"
        png_path = td_path / "eq.png"
        html_path.write_text(page_html, encoding="utf-8")

        cmd = [
            binary,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--hide-scrollbars",
            f"--window-size={width},{height}",
            f"--screenshot={png_path}",
            html_path.as_uri(),
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0 or not png_path.is_file():
            raise RuntimeError(
                f"Chromium screenshot failed (rc={proc.returncode}): {proc.stderr.strip()}"
            )
        from PIL import Image

        with Image.open(png_path) as img:
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="PNG", optimize=False)
            return buf.getvalue()


def _select_entries(limit: int | None) -> list[FixtureEntry]:
    if limit is None:
        return list(FIXTURE_ENTRIES)
    if limit <= 0:
        raise ValueError("limit must be positive")
    # Preserve both train and test splits when slicing for smoke runs.
    trains = [e for e in FIXTURE_ENTRIES if e.split == "train"]
    tests = [e for e in FIXTURE_ENTRIES if e.split == "test"]
    n_test = max(1, min(len(tests), max(1, round(limit * len(tests) / len(FIXTURE_ENTRIES)))))
    n_train = max(0, min(len(trains), limit - n_test))
    return trains[:n_train] + tests[:n_test]


def mint_fixture(
    out_dir: str | Path,
    *,
    renderer: Literal["auto", "pillow", "chromium"] = "auto",
    chromium_bin: str | None = None,
    katex_dir: Path | None = None,
    require_typeset: bool = False,
    limit: int | None = None,
    write_images: bool = False,
    seal: bool = False,
    name: str = "latex_ocr_fixture",
    max_blind: int = 40,
) -> dict[str, Any]:
    """Render the CC0 LaTeX-OCR fixture dataset to Parquet + JSONL and optionally seal it.

    With ``renderer="auto"`` (default), renders real typeset math via headless Chromium +
    local KaTeX whenever both are available, and falls back to Pillow plain-text rendering
    only when ``require_typeset=False`` (explicitly flagging ``typeset_math=False`` and
    ``plain_text_fallback=True`` in the returned summary and JSONL metadata).
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    resolved_chromium, resolved_katex = chromium_katex_available(
        chromium_bin=chromium_bin, katex_dir=katex_dir
    )
    if renderer == "auto":
        if resolved_chromium is not None and resolved_katex is not None:
            effective_renderer: Literal["pillow", "chromium"] = "chromium"
        elif require_typeset:
            raise RuntimeError(
                "latex_typeset_renderer_unavailable: Chromium and local KaTeX are required for "
                "real typeset math rendering (pass --renderer pillow for offline plain-text fallback)."
            )
        else:
            effective_renderer = "pillow"
    elif renderer == "chromium":
        if require_typeset and (resolved_chromium is None or resolved_katex is None):
            raise RuntimeError(
                "latex_typeset_renderer_unavailable: Chromium and local KaTeX are required when "
                "require_typeset=True."
            )
        effective_renderer = "chromium"
    elif renderer == "pillow":
        if require_typeset:
            raise RuntimeError(
                "latex_typeset_renderer_unavailable: pillow renders raw LaTeX source text, "
                "not typeset math (forbidden when require_typeset=True)."
            )
        effective_renderer = "pillow"
    else:
        raise ValueError(
            f"unsupported renderer {renderer!r}; expected 'auto', 'pillow', or 'chromium'"
        )

    typeset_math = bool(effective_renderer == "chromium" and resolved_katex is not None)
    plain_text_fallback = not typeset_math
    renderer_label = (
        "chromium+katex"
        if typeset_math
        else ("chromium_plain_text_fallback" if effective_renderer == "chromium" else "pillow_plain_text_fallback")
    )

    out_path = Path(out_dir).resolve()
    parquet_dir = out_path / "parquet"
    parquet_dir.mkdir(parents=True, exist_ok=True)
    images_dir = out_path / "images"
    if write_images:
        images_dir.mkdir(parents=True, exist_ok=True)

    entries = _select_entries(limit)
    rows_by_split: dict[str, list[dict[str, Any]]] = {"train": [], "test": []}
    jsonl_lines: list[str] = []

    for entry in entries:
        if effective_renderer == "pillow":
            png_bytes = render_expression_pillow(entry.text)
        else:
            png_bytes = render_expression_chromium(
                entry.text,
                chromium_bin=resolved_chromium or chromium_bin,
                katex_dir=resolved_katex or katex_dir,
                require_katex=require_typeset,
            )

        image_rel: str | None = None
        if write_images:
            split_img_dir = images_dir / entry.split
            split_img_dir.mkdir(parents=True, exist_ok=True)
            img_path = split_img_dir / f"{entry.id}.png"
            img_path.write_bytes(png_bytes)
            image_rel = img_path.relative_to(out_path).as_posix()

        rows_by_split[entry.split].append(
            {
                "row_key": entry.row_key,
                "id": entry.id,
                "split": entry.split,
                "text": entry.text,
                "image": png_bytes,
            }
        )
        meta_row: dict[str, Any] = {
            "row_key": entry.row_key,
            "id": entry.id,
            "split": entry.split,
            "domain": entry.domain,
            "text": entry.text,
            "license": "CC0-1.0",
            "renderer": renderer_label,
            "typeset_math": typeset_math,
        }
        if image_rel is not None:
            meta_row["image_path"] = image_rel
        jsonl_lines.append(json.dumps(meta_row, ensure_ascii=False))

    schema = pa.schema(
        [
            ("row_key", pa.string()),
            ("id", pa.string()),
            ("split", pa.string()),
            ("text", pa.string()),
            ("image", pa.binary()),
        ]
    )
    parquet_files: list[str] = []
    for split, split_rows in rows_by_split.items():
        if not split_rows:
            continue
        pq_path = parquet_dir / f"{split}.parquet"
        pq.write_table(pa.Table.from_pylist(split_rows, schema=schema), pq_path, row_group_size=50)
        parquet_files.append(pq_path.relative_to(out_path).as_posix())

    jsonl_path = out_path / "metadata.jsonl"
    jsonl_path.write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")

    summary: dict[str, Any] = {
        "name": name,
        "license": "CC0-1.0",
        "renderer": effective_renderer,
        "renderer_label": renderer_label,
        "typeset_math": typeset_math,
        "plain_text_fallback": plain_text_fallback,
        "total": len(entries),
        "counts": {split: len(rows) for split, rows in rows_by_split.items()},
        "parquet_files": parquet_files,
        "metadata_jsonl": jsonl_path.relative_to(out_path).as_posix(),
    }

    if seal:
        from fi.alk.harness.corpora.__main__ import _write_minimal_corpus_environment
        from fi.alk.harness.corpora.adapters.latex_ocr import LatexOcrFixtureAdapter
        from fi.alk.harness.corpora.index import count_corpus_document_overlap, index_corpus
        from fi.alk.harness.corpora.manifest import seal_corpus_suite
        from fi.alk.harness.corpora.releases import (
            select_blind_handles,
            verify_blind_handles_load,
        )
        from fi.alk.harness.corpora.verdict import latex_ocr_verifier, verifier_id_of

        adapter = LatexOcrFixtureAdapter()
        index_dir = out_path / "index"
        report = index_corpus(adapter, parquet_dir, index_dir)
        blind_handles, replaced = select_blind_handles(
            report.document,
            index_dir=index_dir,
            source_root=parquet_dir,
            adapter=adapter,
            max_blind=max_blind,
        )
        doc_overlap = count_corpus_document_overlap(report.document, index_dir)
        blind_load_failures = verify_blind_handles_load(
            report.document,
            blind_handles,
            index_dir=index_dir,
            source_root=parquet_dir,
            adapter=adapter,
            verify_render=True,
        )
        if doc_overlap != 0 or blind_load_failures != 0:
            raise RuntimeError(
                f"latex_ocr_fixture proof verification failed "
                f"(document_overlap={doc_overlap}, blind_load_failures={blind_load_failures})"
            )
        bundle_dir = out_path / "bundle"
        env_digest = _write_minimal_corpus_environment(
            bundle_dir / "environment",
            name=name,
            adapter_name=adapter.name,
        )
        proofs = {
            "engine": "corpus_index",
            "snapshot": report.document.snapshot,
            "document_overlap": doc_overlap,
            "blind_load_failures": blind_load_failures,
            "blind_replaced_candidates": replaced,
            "blind_count": len(blind_handles),
            "media_bytes_read": report.media_bytes_read,
        }
        sealed = seal_corpus_suite(
            bundle_dir / "suite",
            name=name,
            environment_digest=env_digest,
            corpus_doc=report.document,
            license_info=adapter.license(),
            verifier_id=verifier_id_of(latex_ocr_verifier),
            blind_handles=blind_handles,
            proofs=proofs,
            attribution_text=adapter.attribution_markdown(),
            hosted=True,
            evaluation_only=adapter.evaluation_only,
            cost_mode=adapter.cost_mode,
            hide_task_identity=adapter.hide_task_identity,
        )
        summary["sealed"] = {
            "bundle_dir": str(bundle_dir),
            "index_dir": str(index_dir),
            "suite_digest": sealed.digest,
            "environment_digest": env_digest,
            "snapshot": sealed.corpus.snapshot,
            "blind_count": sealed.corpus.blind_count,
            "verifier_id": sealed.corpus.verifier_id,
            "license_spdx": sealed.corpus.license.spdx,
            "commercial_use": sealed.corpus.license.commercial_use,
        }

    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mint (and optionally seal) the 240-expression CC0 LaTeX-OCR fixture pack."
    )
    parser.add_argument("--out", required=True, help="Output directory for Parquet, JSONL, and bundle.")
    parser.add_argument(
        "--renderer",
        choices=("auto", "chromium", "pillow"),
        default="auto",
        help="Image renderer (default: auto = Chromium+KaTeX when available, else pillow plain-text fallback).",
    )
    parser.add_argument(
        "--require-typeset",
        action="store_true",
        help="Fail closed unless real Chromium+KaTeX typeset math rendering is available.",
    )
    parser.add_argument("--chromium-bin", default=None, help="Path to Chromium binary (chromium mode).")
    parser.add_argument("--katex-dir", type=Path, default=None, help="Local KaTeX dist directory.")
    parser.add_argument("--limit", type=int, default=None, help="Optional cap on number of minted rows.")
    parser.add_argument("--write-images", action="store_true", help="Also write individual PNG files.")
    parser.add_argument("--seal", action="store_true", help="Index and seal as hosted CC0-1.0 bundle.")
    parser.add_argument("--name", default="latex_ocr_fixture", help="Sealed corpus release name.")
    parser.add_argument("--max-blind", type=int, default=40, help="Max blind test handles when sealing.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    summary = mint_fixture(
        args.out,
        renderer=args.renderer,
        chromium_bin=args.chromium_bin,
        katex_dir=args.katex_dir,
        require_typeset=args.require_typeset,
        limit=args.limit,
        write_images=args.write_images,
        seal=args.seal,
        name=args.name,
        max_blind=args.max_blind,
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
