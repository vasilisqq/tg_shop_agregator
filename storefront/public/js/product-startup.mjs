const BOX_OPEN_DURATION = 540;

export function openStartupBox(startup, signal) {
  const lid = startup.querySelector("[data-box-lid]");
  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  if (!lid || reducedMotion.matches) return;

  let start;
  function draw(now) {
    if (signal?.aborted || startup.hidden || reducedMotion.matches) return;
    start ??= now;
    const progress = Math.min((now - start) / BOX_OPEN_DURATION, 1);
    const angle = (48 - 138 * (1 - progress) ** 3) * Math.PI / 180;
    // Project the moving corners around the fixed SVG hinge: (60, 68) to (211, 75).
    const x = -7 * Math.cos(angle) + 51 * Math.sin(angle);
    const y = -92 * Math.cos(angle) - 34 * Math.sin(angle);
    lid.setAttribute("d", `M${(60 + x).toFixed(2)} ${(68 + y).toFixed(2)} ${(211 + x).toFixed(2)} ${(75 + y).toFixed(2)} 211 75 60 68Z`);
    if (progress < 1) requestAnimationFrame(draw);
  }
  requestAnimationFrame(draw);
}
