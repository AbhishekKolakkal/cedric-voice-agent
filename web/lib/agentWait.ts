// Wait for the agent (Cedric) to join the room. With both server slots taken
// LiveKit doesn't dispatch an agent, so the page must not wait forever.
// Structural types only, so `npm test` runs it with a fake room.

export type ParticipantLike = { isAgent?: boolean; kind?: unknown };
export type RoomLike = {
  remoteParticipants: Map<string, ParticipantLike>;
  on(event: string, fn: (p: ParticipantLike) => void): unknown;
  off(event: string, fn: (p: ParticipantLike) => void): unknown;
};

export const AGENT_WAIT_MS = 15000;
export const BUSY_MESSAGE = "All guides are busy, please try again in a few minutes.";

const isAgent = (p: ParticipantLike) => p.isAgent === true;

/** Resolves true when an agent is (or becomes) present, false after `ms`. */
export function waitForAgent(room: RoomLike, ms = AGENT_WAIT_MS,
                             event = "participantConnected"): Promise<boolean> {
  if ([...room.remoteParticipants.values()].some(isAgent)) return Promise.resolve(true);
  return new Promise((resolve) => {
    const onJoin = (p: ParticipantLike) => {
      if (!isAgent(p)) return;
      clearTimeout(timer);
      room.off(event, onJoin);
      resolve(true);
    };
    const timer = setTimeout(() => {
      room.off(event, onJoin);
      resolve(false);
    }, ms);
    room.on(event, onJoin);
  });
}
