"""Synthetic panel estimation demo (zero external data dependencies)."""

import csv
import math
import random
from pathlib import Path

OUT = Path(__file__).resolve().parent / "out"
OUT.mkdir(exist_ok=True)


def run():
    rng = random.Random(2026)
    n_units, n_periods = 50, 8
    xs, ys, u_means_x, u_means_y = [], [], [], []
    unit_rows = []
    for u in range(n_units):
        alpha = rng.gauss(0.0, 1.5)
        u_x, u_y = [], []
        for t in range(n_periods):
            x = alpha + 0.3 * t + rng.gauss(0.0, 0.8)
            y = -0.5 * alpha - 0.1 * t + 0.02 * x + rng.gauss(0.0, 0.6)
            xs.append(x)
            ys.append(y)
            u_x.append(x)
            u_y.append(y)
            unit_rows.append((u, t, x, y))
        u_means_x.append(sum(u_x) / n_periods)
        u_means_y.append(sum(u_y) / n_periods)

    def ols_1d(x_vals, y_vals):
        n = len(x_vals)
        mx = sum(x_vals) / n
        my = sum(y_vals) / n
        sxx = sum((x - mx) ** 2 for x in x_vals)
        sxy = sum((x - mx) * (y - my) for x, y in zip(x_vals, y_vals))
        b = sxy / sxx
        a = my - b * mx
        rss = sum((y - (a + b * x)) ** 2 for x, y in zip(x_vals, y_vals))
        se = math.sqrt((rss / (n - 2)) / sxx)
        z = abs(b / se)
        p = math.erfc(z / math.sqrt(2.0))
        return n, b, se, p

    # Pooled OLS
    n_p, b_p, se_p, p_p = ols_1d(xs, ys)

    # Within (unit + time demeaned)
    t_mx = [sum(r[2] for r in unit_rows if r[1] == t) / n_units for t in range(n_periods)]
    t_my = [sum(r[3] for r in unit_rows if r[1] == t) / n_units for t in range(n_periods)]
    g_mx = sum(xs) / len(xs)
    g_my = sum(ys) / len(ys)
    dx = [x - u_means_x[u] - t_mx[t] + g_mx for u, t, x, _ in unit_rows]
    dy = [y - u_means_y[u] - t_my[t] + g_my for u, t, _, y in unit_rows]
    n_fe, b_fe, se_fe, p_fe = ols_1d(dx, dy)

    rows = [
        {"": "pooled", "N": n_p, "b": b_p, "se": se_p, "p": p_p},
        {"": "twfe", "N": n_fe, "b": b_fe, "se": se_fe, "p": p_fe},
    ]
    with (OUT / "results.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["", "N", "b", "se", "p"])
        w.writeheader()
        w.writerows(rows)


if __name__ == "__main__":
    run()
