// node --experimental-strip-types --test lib/agentWait.test.ts
import { test } from "node:test";
import assert from "node:assert/strict";
import { waitForAgent, type ParticipantLike, type RoomLike } from "./agentWait.ts";

function fakeRoom(present: ParticipantLike[] = []) {
  const handlers = new Set<(p: ParticipantLike) => void>();
  const room: RoomLike & { join(p: ParticipantLike): void; listeners(): number } = {
    remoteParticipants: new Map(present.map((p, i) => [`p${i}`, p])),
    on: (_e, fn) => handlers.add(fn),
    off: (_e, fn) => handlers.delete(fn),
    join: (p) => [...handlers].forEach((fn) => fn(p)),
    listeners: () => handlers.size,
  };
  return room;
}

test("agent already in the room", async () => {
  assert.equal(await waitForAgent(fakeRoom([{ isAgent: true }]), 50), true);
});

test("agent joins in time; other visitors don't count", async () => {
  const room = fakeRoom();
  const p = waitForAgent(room, 500);
  room.join({ isAgent: false });
  setTimeout(() => room.join({ isAgent: true }), 20);
  assert.equal(await p, true);
  assert.equal(room.listeners(), 0);
});

test("no agent (all slots busy): false after the timeout, listener removed", async () => {
  const room = fakeRoom();
  const t0 = Date.now();
  assert.equal(await waitForAgent(room, 60), false);
  assert.ok(Date.now() - t0 >= 55);
  assert.equal(room.listeners(), 0);
});
