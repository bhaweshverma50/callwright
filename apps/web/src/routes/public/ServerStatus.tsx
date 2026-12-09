import { useQuery, useQueryClient } from "@tanstack/react-query";
import { LoaderCircle, RotateCw } from "lucide-react";
import { useEffect } from "react";
import { authConfigQuery } from "../../api/auth";
import { WAKE_EXPECTED_MS, inlineWake, resetWake, useWakeState } from "../../api/wakeGate";
import { Button, FormAlert } from "../../components";
import { useElapsed } from "../../lib/useElapsed";

/** Past this a pending first request is a cold start, and the page says so. */
export const COLD_HINT_MS = 3_000;

/**
 * Server reachability for the sign-in, register and password pages. Reads /auth/config (which also
 * says whether Google sign-in is on) and the wake gate: a cold start shows progress above the form,
 * an unreachable server shows a retry. Nothing shows once the server answers.
 */
export function ServerStatus() {
  const config = useQuery(authConfigQuery);
  const wake = useWakeState();
  const queryClient = useQueryClient();
  const loading = config.isPending || (config.isError && config.isFetching);
  const waking = wake.status === "waking";
  const elapsed = useElapsed(loading || waking);

  // These pages show the wake-up themselves, so the form stays usable under it.
  useEffect(() => inlineWake.claim(), []);

  if (wake.status === "failed" || (config.isError && !config.isFetching))
    return (
      <FormAlert
        tone="warning"
        action={
          <Button
            size="sm"
            variant="secondary"
            icon={<RotateCw aria-hidden />}
            className="self-start"
            onClick={() => {
              resetWake();
              void queryClient.invalidateQueries();
            }}
          >
            Try again
          </Button>
        }
      >
        Can&apos;t reach Callwright right now. The server may still be starting; try again in a moment.
      </FormAlert>
    );

  if (!waking && !(loading && elapsed >= COLD_HINT_MS)) return null;
  const since = waking ? Date.now() - wake.startedAt : elapsed;
  const percent = Math.min(95, Math.round((since / WAKE_EXPECTED_MS) * 100));
  return (
    <FormAlert
      tone="info"
      action={
        <div
          role="progressbar"
          aria-label="Starting the server"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={percent}
          className="h-1 w-full overflow-hidden rounded-full bg-accent/15"
        >
          <div className="h-full rounded-full bg-accent transition-[width] duration-700 ease-out" style={{ width: `${percent}%` }} />
        </div>
      }
    >
      <span className="inline-flex items-center gap-2 font-medium">
        <LoaderCircle className="size-3.5 motion-safe:animate-spin" aria-hidden />
        Waking the server from a cold start
      </span>
      <span className="block">
        It sleeps when nobody is using it, so this usually takes a minute, and several if the database was asleep too. You can fill in the form
        meanwhile.
      </span>
    </FormAlert>
  );
}

/** Shown under a submit button whose request is taking long enough to be a cold start. */
export function SlowHint({ pending }: { pending: boolean }) {
  const elapsed = useElapsed(pending);
  if (elapsed < COLD_HINT_MS + 1_000) return null;
  return (
    <p role="status" className="mt-1 flex items-center gap-2 text-[13px] text-fg-3">
      <LoaderCircle className="size-3.5 motion-safe:animate-spin" aria-hidden />
      Still working. The server may be waking from a cold start, which can take a few minutes.
    </p>
  );
}
