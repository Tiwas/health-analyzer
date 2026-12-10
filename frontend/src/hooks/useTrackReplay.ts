import { useEffect, useRef, type Dispatch, type SetStateAction } from 'react';

interface UseTrackReplayOptions {
  playing: boolean;
  pointCount: number;
  hoverIdx: number;
  replaySpeed: number;
  setHoverIdx: Dispatch<SetStateAction<number>>;
  setPlaying: Dispatch<SetStateAction<boolean>>;
}

const MIN_STEP_MS = 50;
const MAX_DT_MS = 250;

/**
 * Advances replay index synced to requestAnimationFrame using wall-clock elapsed time so playback
 * speed stays proportional across refresh rates while never starving slower GPUs or software WebGL.
 */
export function useTrackReplay({
  playing,
  pointCount,
  hoverIdx,
  replaySpeed,
  setHoverIdx,
  setPlaying,
}: UseTrackReplayOptions): void {
  const posRef = useRef<number | null>(null);
  const hoverIdxRef = useRef(hoverIdx);
  hoverIdxRef.current = hoverIdx;

  useEffect(() => {
    if (!playing || pointCount < 2) {
      posRef.current = null;
      return;
    }

    const stepsPerMs = ((pointCount / 350) * replaySpeed) / 80;
    let rafId = 0;
    let lastStepTime = performance.now();
    let stopped = false;

    const tick = (now: number) => {
      if (stopped) return;
      const dt = now - lastStepTime;
      if (dt >= MIN_STEP_MS) {
        const clampedDt = Math.min(MAX_DT_MS, dt);
        lastStepTime = now;
        const cur = hoverIdxRef.current;
        if (cur >= pointCount - 1) {
          posRef.current = null;
          stopped = true;
          setPlaying(false);
          return;
        }
        const step = stepsPerMs * clampedDt;
        // Re-sync float cursor if user scrubbed the timeline externally
        if (
          posRef.current === null ||
          Math.abs(Math.floor(posRef.current) - cur) > Math.max(2, Math.ceil(step) + 1)
        ) {
          posRef.current = cur;
        }
        const nextFloat = posRef.current + step;
        posRef.current = nextFloat;
        const nextIdx = Math.min(pointCount - 1, Math.floor(nextFloat));
        setHoverIdx(nextIdx);
        if (nextIdx >= pointCount - 1) {
          stopped = true;
          setPlaying(false);
          return;
        }
      }
      rafId = window.requestAnimationFrame(tick);
    };

    rafId = window.requestAnimationFrame(tick);
    return () => {
      stopped = true;
      window.cancelAnimationFrame(rafId);
    };
  }, [playing, pointCount, replaySpeed, setHoverIdx, setPlaying]);
}
