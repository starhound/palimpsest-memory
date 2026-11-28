const BASE_RADII = Object.freeze({
  memory: 4.4,
  entity: 3.5,
  repository: 6,
  document: 6,
  citation: 2.3,
  source: 2.3,
});

const clamp = (value, low, high) => Math.max(low, Math.min(high, value));

/** Keep camera perspective in node size; projectedScale comes from project3D(). */
export function nodeRadius(node, projectedScale, { active = false } = {}) {
  const base = BASE_RADII[node?.type] ?? 2.3;
  const scale = Number.isFinite(projectedScale) && projectedScale > 0 ? projectedScale : 1;
  return base * Math.max(0.08, scale * 1.5) * (active ? 1.12 : 1);
}

function nodePath(ctx, x, y, radius, type) {
  ctx.beginPath();
  if (type === 'repository') {
    ctx.moveTo(x, y - radius);
    ctx.lineTo(x + radius, y);
    ctx.lineTo(x, y + radius);
    ctx.lineTo(x - radius, y);
    ctx.closePath();
  } else if (type === 'document') {
    const fold = radius * 0.38;
    ctx.moveTo(x - radius, y - radius);
    ctx.lineTo(x + radius - fold, y - radius);
    ctx.lineTo(x + radius, y - radius + fold);
    ctx.lineTo(x + radius, y + radius);
    ctx.lineTo(x - radius, y + radius);
    ctx.closePath();
  } else {
    ctx.arc(x, y, radius, 0, Math.PI * 2);
  }
}

function isUnreviewed(node) {
  const statuses = [node?.provenance, node?.review_state, node?.state].map(value =>
    String(value || '').toLowerCase(),
  );
  return statuses.some(status =>
    ['legacy', 'unreviewed'].includes(status),
  );
}

function colorAt(hue, saturation, lightness, alpha = 1) {
  return `hsl(${hue} ${saturation}% ${clamp(lightness, 0, 100)}% / ${alpha})`;
}

/** Draw a shaded point surface. Selection rings and labels belong to the caller. */
export function paintNodeSurface(
  ctx,
  { x, y, radius, node, visual, active = false },
) {
  if (
    !ctx ||
    !node ||
    !visual ||
    ![x, y, radius].every(Number.isFinite) ||
    radius <= 0
  ) {
    return;
  }

  const hue = Number.isFinite(visual.hue) ? visual.hue : 208;
  const saturation = Number.isFinite(visual.saturation) ? visual.saturation : 64;
  const lightness = Number.isFinite(visual.lightness) ? visual.lightness : 60;
  const alpha = Number.isFinite(visual.alpha) ? clamp(visual.alpha, 0, 1) : 1;
  const type = node.type;

  ctx.save();
  ctx.globalAlpha = alpha;
  nodePath(ctx, x, y, radius, type);

  if (isUnreviewed(node)) {
    // Legacy and explicitly unreviewed records retain their hollow marker.
    ctx.strokeStyle = colorAt(hue, saturation, lightness + (active ? 18 : 8));
    ctx.lineWidth = Math.max(0.8, radius * 0.075);
    ctx.stroke();
    ctx.restore();
    return;
  }

  ctx.save();
  ctx.clip();
  // One offset radial gradient supplies the upper-left specular highlight,
  // broad diffuse falloff, and dark lower rim with one gradient per node.
  const diffuse = ctx.createRadialGradient(
    x - radius * 0.38,
    y - radius * 0.42,
    radius * 0.015,
    x,
    y,
    radius * 1.42,
  );
  diffuse.addColorStop(0, colorAt(hue, saturation * 0.35, lightness + 45));
  diffuse.addColorStop(0.09, colorAt(hue, saturation * 0.62, lightness + 34));
  diffuse.addColorStop(0.25, colorAt(hue, saturation, lightness + 18));
  diffuse.addColorStop(0.63, colorAt(hue, saturation, lightness));
  diffuse.addColorStop(0.88, colorAt(hue, saturation, lightness - 13));
  diffuse.addColorStop(1, colorAt(hue, saturation, lightness - 29));
  ctx.fillStyle = diffuse;
  ctx.fillRect(x - radius, y - radius, radius * 2, radius * 2);

  if (type === 'repository') {
    // A restrained facet keeps repositories distinct as beveled diamonds.
    ctx.beginPath();
    ctx.moveTo(x, y - radius * 0.82);
    ctx.lineTo(x + radius * 0.18, y - radius * 0.18);
    ctx.lineTo(x - radius * 0.18, y + radius * 0.18);
    ctx.closePath();
    ctx.fillStyle = 'rgba(255,255,255,0.2)';
    ctx.fill();
  } else if (type === 'document') {
    const fold = radius * 0.38;
    ctx.beginPath();
    ctx.moveTo(x + radius - fold, y - radius);
    ctx.lineTo(x + radius - fold, y - radius + fold);
    ctx.lineTo(x + radius, y - radius + fold);
    ctx.closePath();
    ctx.fillStyle = 'rgba(4,12,21,0.28)';
    ctx.fill();
    ctx.beginPath();
    ctx.moveTo(x + radius - fold, y - radius);
    ctx.lineTo(x + radius - fold, y - radius + fold);
    ctx.lineTo(x + radius, y - radius + fold);
    ctx.strokeStyle = 'rgba(255,255,255,0.55)';
    ctx.lineWidth = Math.max(0.7, radius * 0.06);
    ctx.stroke();
  }

  ctx.restore();
  ctx.strokeStyle = colorAt(hue, saturation * 0.8, lightness + 19, 0.86);
  ctx.lineWidth = Math.max(0.6, radius * 0.045);
  nodePath(ctx, x, y, radius, type);
  ctx.stroke();
  ctx.restore();
}
