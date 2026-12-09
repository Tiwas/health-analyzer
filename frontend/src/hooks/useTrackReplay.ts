import { useEffect, type Dispatch, type SetStateAction } from 'react';

interface UseTrackReplayOptions {
  playing: boolean;
  pointCount: number;
  replaySpeed: number;
  setHoverIdx: Dispatch<SetStateAction<number>>;
  setPlaying: Dispatch<SetStateAction<boolean>>;
}

/** Advances replay index at an interval and step size proportional to replaySpeed. */
export function useTrackReplay({
  playing,
  pointCount,
  replaySpeed,
  setHoverIdx,
  setPlaying,
}: UseTrackReplayOptions): void {
  useEffect(() => {
    if (!playing || pointCount < 2) return;
    const rawStep = (pointCount / 350) * replaySpeed;
    const step = rawStep >= 1 ? Math.max(1, Math.round(rawStep)) : 1;
    const intervalMs = rawStep >= 1 ? 80 : Math.max(40, Math.round(80 / rawStep));
    const id = window.setInterval(() => {
      setHoverIdx((prev) => {
        if (prev >= pointCount - 1) {
          setPlaying(false);
          return prev;
        }
        return Math.min(pointCount - 1, prev + step);
      });
    }, intervalMs);
    return () => window.clearInterval(id);
  }, [playing, pointCount, replaySpeed, setHoverIdx, setPlaying]);
}
