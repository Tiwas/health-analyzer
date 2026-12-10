import { useEffect, useRef, type Dispatch, type SetStateAction } from 'react';

interface UseTrackReplayOptions {
  playing: boolean;
  pointCount: number;
  replaySpeed: number;
  setHoverIdx: Dispatch<SetStateAction<number>>;
  setPlaying: Dispatch<SetStateAction<boolean>>;
}

const TICK_MS = 50;

/**
 * Advances replay index on a fixed 50ms clock using a floating-point accumulator
 * so 0.5x, 1x, 2x, and 4x speeds remain strictly proportional across both short and long tracks.
 */
export function useTrackReplay({
  playing,
  pointCount,
  replaySpeed,
  setHoverIdx,
  setPlaying,
}: UseTrackReplayOptions): void {
  const posRef = useRef<number | null>(null);

  useEffect(() => {
    if (!playing || pointCount < 2) {
      posRef.current = null;
      return;
    }

    const stepPerTick = (pointCount / 350) * replaySpeed * (TICK_MS / 80);

    const id = window.setInterval(() => {
      setHoverIdx((prev) => {
        if (prev >= pointCount - 1) {
          posRef.current = null;
          setPlaying(false);
          return prev;
        }
        // Re-sync float cursor if user scrubbed the timeline externally
        if (posRef.current === null || Math.abs(Math.floor(posRef.current) - prev) > Math.max(2, Math.ceil(stepPerTick) + 1)) {
          posRef.current = prev;
        }
        const nextFloat = posRef.current + stepPerTick;
        posRef.current = nextFloat;
        const nextIdx = Math.min(pointCount - 1, Math.floor(nextFloat));
        if (nextIdx >= pointCount - 1) {
          setPlaying(false);
        }
        return nextIdx;
      });
    }, TICK_MS);

    return () => window.clearInterval(id);
  }, [playing, pointCount, replaySpeed, setHoverIdx, setPlaying]);
}
