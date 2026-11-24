# Workbench Motion Primitives

Zero-dependency MIT interaction helpers backing `frontend/src/styles/motion.css`:

| File | Responsibility |
| :--- | :--- |
| [`sliding.ts`](sliding.ts) | Measures active/hovered item bounds and writes `--osd-slide-*` custom properties for smooth `::before` indicator pills. |
| [`AnimatedNumber.tsx`](AnimatedNumber.tsx) | Smooth ease-out cubic number interpolation for live telemetry metrics, deterministic under reduced motion and jsdom. |
| [`install.ts`](install.ts) | Coordinated document-level installer for sliding indicators, staggered list/grid indices, and smooth `<details>` accordions. |
