import { expect, it } from "vitest";
import { createSpoken } from "./spoken";

/** Goes on for `seconds` in steps of 50 ms, as the page does. */
function person() {
  const spoken = createSpoken();
  let now = 100;
  spoken.tick(now);
  return {
    write: spoken.write,
    wait(seconds: number) {
      const said = [];
      for (let i = 0; i < Math.round(seconds * 20); i++) {
        now += 0.05;
        said.push(spoken.tick(now));
      }
      return {
        states: [...new Set(said.map(({ state }) => state))],
        felt: said.flatMap(({ feeling }) => feeling ?? []),
        feltAfter: said.findIndex(({ feeling }) => feeling) / 20,
        spokeFor: said.filter(({ state }) => state === "speaking").length / 20,
        open: Math.max(...said.map(({ level }) => level)),
      };
    },
  };
}
const WORDS = "The river house keeps a small light on in the garden. ";

it("thinks until the first words are there", () => {
  const she = person();
  she.write("", true);
  expect(she.wait(2)).toMatchObject({ states: ["thinking"], open: 0 });
});

it("says a reply that came in a moment at the pace of a voice", () => {
  const she = person();
  she.write("", true);
  she.write(WORDS.repeat(2), true);
  she.write(WORDS.repeat(2), false);
  const { spokeFor, open, states } = she.wait(12);
  expect(spokeFor).toBeGreaterThan(5);
  expect(spokeFor).toBeLessThan(8);
  expect(open).toBeGreaterThan(0.5);
  expect(states).toEqual(["speaking", "listening"]);
});

it("does not go on for ever after a long reply", () => {
  const she = person();
  she.write("", true);
  she.write(WORDS.repeat(60), true);
  she.write(WORDS.repeat(60), false);
  expect(she.wait(30).spokeFor).toBeLessThan(15);
});

it("waits for more words when it has said all there are", () => {
  const she = person();
  she.write("", true);
  she.write("Well, ", true);
  expect(she.wait(3).states).toEqual(["speaking", "thinking"]);
  she.write("Well, let me see.", true);
  expect(she.wait(0.5).states).toEqual(["speaking"]);
});

it("feels a sentence when it says that sentence, not when it is written", () => {
  const she = person();
  she.write("", true);
  const text = `${WORDS}I am so sorry about your dog. 😢`;
  she.write(text, true);
  she.write(text, false);
  const { felt, feltAfter } = she.wait(12);
  expect(felt).toEqual(["sadness"]);
  // The first sentence takes about three seconds.
  expect(feltAfter).toBeGreaterThan(2.5);
  expect(feltAfter).toBeLessThan(4);
});

it("shows one feeling before the next", () => {
  const she = person();
  she.write("", true);
  she.write("Oh no. 😟 It broke. 😢 But wow. 😲", true);
  she.write("Oh no. 😟 It broke. 😢 But wow. 😲", false);
  expect(she.wait(1).felt).toEqual(["worry"]);
  expect(she.wait(1).felt).toEqual([]);
  // The newest one that is due; what lies between was too short to see.
  expect(she.wait(2).felt).toEqual(["surprise"]);
});

it("is silent about a reply that was there when the chat was opened", () => {
  const she = person();
  she.write("So sad 😢", false);
  expect(she.wait(3)).toMatchObject({ states: ["listening"], felt: [] });
});

it("goes on in the middle when the page comes back to a reply", () => {
  const she = person();
  she.write("So sad 😢", true);
  expect(she.wait(1)).toMatchObject({ felt: [], spokeFor: 0 });
  she.write("So sad 😢 but look 😲", true);
  expect(she.wait(3).felt).toEqual(["surprise"]);
});

it("says the new answer after Retry, also when it opens like the old one", () => {
  const she = person();
  she.write("Yes 😊", true);
  expect(she.wait(1)).toMatchObject({ felt: [], spokeFor: 0 });
  she.write("", true);
  she.write("Yes 😊 and more", true);
  she.write("Yes 😊 and more", false);
  expect(she.wait(3).felt).toEqual(["joy"]);
});

it("says nothing when the old answer is put back", () => {
  const she = person();
  she.write("So sad 😢", true);
  she.write("", true);
  she.write("So sad 😢", false);
  expect(she.wait(3)).toMatchObject({ states: ["listening"], felt: [] });
});

it("stops the old answer when a new one is asked for", () => {
  const she = person();
  she.write("", true);
  she.write(WORDS.repeat(4), true);
  she.write(WORDS.repeat(4), false);
  she.wait(1);
  she.write("", true);
  expect(she.wait(1).states).toEqual(["thinking"]);
});

it("speaks when the first words come together with the start", () => {
  const she = person();
  she.write("", false);
  she.write("Good morning to you.", true);
  expect(she.wait(0.5).states).toEqual(["speaking"]);
});
