/**
 * A paged chat says what is loaded rather than implying it is everything.
 *
 * The chat window shows one line at the top once the pager has nothing older
 * (startLineText in historyPaging.ts, tested there), and SessionControls'
 * count is of the messages loaded on screen, not of the chat's live history.
 *
 * Vitest runs in `environment: 'node'` here and the repo carries no DOM
 * harness, so this reads the component sources.
 */

import { describe, it, expect } from "vitest";
import chatList from "./ChatMessageList.svelte?raw";
import sessionControls from "./SessionControls.svelte?raw";
import page from "../../routes/+page.svelte?raw";

describe("the chat window's top line", () => {
    it("comes from the pager through startLineText, the one line for both ends", () => {
        expect(chatList).toMatch(/startLineText\(pager, displayMessages\.length > 0, undefined, archiveCount\)/);
        expect(chatList.match(/<div class="history-boundary">\{startLine\}<\/div>/g)).toHaveLength(1);
        // A second, separate boundary line would draw two lines at the top.
        expect(chatList).not.toMatch(/boundaryLineText\(/);
    });
});

describe("SessionControls' message count", () => {
    it("is labelled as loaded and formats N of M with live history tooltip", () => {
        const row = sessionControls.match(/<div\s+class="token-row[^"]*"\s+title="([^"]*)"[^>]*>\s*<span class="token-label">([^<]*)<\/span>\s*<span class="token-value">([^<]*)<\/span>/);
        expect(row?.[1]).toContain("live history since the last reset");
        expect(row?.[1]).toContain("excluding archived sessions");
        expect(row?.[2]).toBe("Loaded");
        expect(row?.[3]).toBe("{loadedCountText(messageCount, liveMessageCount)}");
        expect(sessionControls).not.toMatch(/title="Number of messages in current conversation"/);
    });

    it("receives liveTotalFor from historyPagers and resets pager on conversation clear", () => {
        expect(page).toContain("liveMessageCount={liveTotalFor($chatHistories.get(activeChatId)?.length ?? 0, $historyPagers.get(activeChatId))}");
        expect(page).toContain("resetPager(convId)");
    });
});
