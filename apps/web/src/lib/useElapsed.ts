import { useEffect, useState } from "react";

/** Milliseconds since `active` last turned true (0 while false), ticking every half second. */
export function useElapsed(active: boolean): number {
  const [since, setSince] = useState<number | null>(null);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) {
      setSince(null);
      return;
    }
    const start = Date.now();
    setSince(start);
    setNow(start);
    const t = setInterval(() => setNow(Date.now()), 500);
    return () => clearInterval(t);
  }, [active]);
  return since === null ? 0 : Math.max(0, now - since);
}
