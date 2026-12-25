import { describe, it, expect } from 'vitest';
import playerRaw from './music/MusicPlayer.svelte?raw';
import createRaw from './music/MusicCreate.svelte?raw';
import settingsRaw from './music/MusicSettings.svelte?raw';
import lyricsRaw from './music/MusicLyrics.svelte?raw';
import { emptyMusicSettings } from '../utils/musicSettings';
import { MUSIC_SETTINGS_SECTIONS, SETTINGS_SECTION_OF } from '../utils/musicSettingsAutosave';

// No mount harness: the gear's card is checked in the source; the save rules are in
// utils/musicSettingsAutosave.test.ts. All music settings sit under the gear, in four sections, and save as they change.
const lf = (s: string) => s.replace(/\r\n/g, '\n');
const player = lf(playerRaw), create = lf(createRaw), settings = lf(settingsRaw);

function sectionOf(name: string): string {
    const at = settings.indexOf(`data-settings-section="${name}"`);
    expect(at).toBeGreaterThan(0);
    const next = MUSIC_SETTINGS_SECTIONS[MUSIC_SETTINGS_SECTIONS.indexOf(name as any) + 1];
    return settings.slice(at, next ? settings.indexOf(`data-settings-section="${next}"`) : settings.indexOf('</section>', at));
}

describe('the gear opens one card with the four sections', () => {
    it('the player renders MusicSettings when the gear is on, and the card names Player, Engines, Lyrics, Describe', () => {
        expect(player).toContain('{#if settingsOpen}');
        expect(player).toContain('<MusicSettings bind:this={settingsCard} section={settingsSection} jump={settingsJump}');
        for (const word of ['PLAYER', 'ENGINES', 'LYRICS', 'DESCRIBE']) {
            expect(settings).toContain(`<span class="section-label">${word}</span>`);
        }
        for (const name of MUSIC_SETTINGS_SECTIONS) expect(settings).toContain(`data-settings-section="${name}"`);
    });

    it('every setting has a section and a field in it; none is left in Create', () => {
        const keys = Object.keys(emptyMusicSettings());
        expect(Object.keys(SETTINGS_SECTION_OF).sort()).toEqual(keys.sort());
        for (const key of keys) {
            const body = sectionOf(SETTINGS_SECTION_OF[key as keyof typeof SETTINGS_SECTION_OF]);
            expect(body, key).toMatch(new RegExp(`bind:(value|checked)=\\{settingsDraft\\.${key}\\}`));
            expect(body, key).toContain(`commit('${key}')`);
        }
        expect(create).not.toContain('settingsDraft');
        expect(create).not.toContain('Save engine settings');
    });

    it('Lyrics holds the transcription, auto-align and LRCLIB; Describe holds the on or off choice', () => {
        const lyrics = sectionOf('lyrics'), describe = sectionOf('describe');
        for (const w of ['Lyrics transcription', 'Auto-align lyrics', 'LRCLIB lookup']) expect(lyrics).toContain(w);
        expect(describe).toMatch(/<select id="ms-describe-alias"[^>]*onchange=\{\(\) => commit\('describe_alias'\)\}/);
        expect(sectionOf('engines')).toContain('data-audiocpp-packages');
    });
});

describe('a setting saves as it changes', () => {
    it('no Save button; a checkbox and a select commit on change', () => {
        expect(settings).not.toMatch(/Save (player|engine) settings|Save settings/);
        expect(settings).toMatch(/<input type="checkbox" bind:checked=\{settingsDraft\.lrclib_enabled\} onchange=\{\(\) => commit\('lrclib_enabled'\)\}/);
        expect(settings).toMatch(/<select id="ms-lyrics-transcriber"[^>]*onchange=\{\(\) => commit\('lyrics_transcriber'\)\}/);
    });

    it('a text or number field commits on change (blur), never on each keystroke', () => {
        const inputs = (settings.match(/<input\b[\s\S]*?\/>/g) ?? []).filter(t => /type="(text|number)"/.test(t));
        expect(inputs.length).toBeGreaterThan(10);  // the pattern still finds the fields
        for (const tag of inputs) {
            expect(tag).toContain('onchange={() => commit(');
            expect(tag).not.toMatch(/\boninput=|\bonkeyup=|\bonkeydown=/);
        }
    });

    it('"Saved" shows beside the field and a refusal shows its message there; the form keeps the value', () => {
        expect(settings).toContain('<span class="saved" role="status">Saved</span>');
        expect(settings).toContain('<span class="field-error" role="alert">{errors[key]}</span>');
        // a refused key is held, so a load that lands later does not put the stored value back over it
        expect(settings).toContain('new Set([...autosave.held(), ...Object.keys(errors)]), lastLoaded)');
    });
});

describe('Create keeps a link to the Engines section', () => {
    it('"Engine settings…" asks the player to open the gear at Engines', () => {
        expect(create).toMatch(/onclick=\{\(\) => onopensettings\?\.\('engines'\)\}\s+title="The \[music\] keys of config\.ini the engine line owns">Engine settings…<\/button>/);
        expect(create).toContain("onopensettings?: (section: 'engines') => void;");
        expect(player).toContain('<MusicCreate onopensettings={openSettings} onopencover={openCoverFromJob} />');
        expect(player).toMatch(/function openSettings\(section: MusicSettingsSection\) \{\s*settingsOpen = true;\s*settingsSection = section;\s*settingsJump \+= 1;/);
    });

    it('the card scrolls to the section when asked', () => {
        expect(settings).toContain('[data-settings-section="${target}"]');
        expect(settings).toContain('scrollIntoView?.({ block: \'start\' })');
    });
});

describe('closing, scrolling and the other review points', () => {
    const lyrics = lf(lyricsRaw);

    it('Close sends the focused field first; the card goes with it: a flush on destroy, nothing touched after', () => {
        expect(settings).toContain('onclick={close} aria-label="Close the player settings"');
        expect(settings).toMatch(/async function close\(\) \{[\s\S]*await autosave\.flush\(\);[\s\S]*onclose\?\.\(\);/);
        expect(settings).toMatch(/onDestroy\(\(\) => \{[\s\S]*destroyed = true;[\s\S]*void autosave\.flush\(\);[\s\S]*clearTimeout/);
        for (const fn of ['showSaved', 'clearErrors']) {
            expect(settings).toMatch(new RegExp(`function ${fn}\\([^)]*\\) \\{\\s*if \\(destroyed\\) return;`));
        }
    });

    it('a Download cell is Saving… or the button, and the click re-checks', () => {
        expect(settings).toContain("{#if dl === 'busy'}");
        expect(settings).toContain("{:else if dl === 'ready' && offer?.kind === 'download'}");
        expect(settings).toContain("if (downloadOf(keys) !== 'ready') return;");
        expect(settings).toContain('refreshingKeys = [...refreshingKeys, ...keys];');
        expect(settings).toContain('.finally(');
    });

    it('Engine settings scrolls to the heading above the section, then the opener forgets it', () => {
        expect(settings).toContain("head?.classList.contains('section-head')");
        expect(settings).toContain('onjumped?.();');
        expect(player).toContain('onjumped={() => (settingsSection = null)}');
    });

    it('Enter commits through one handler on the card; the package table scrolls sideways', () => {
        expect(settings).toContain('onkeydown={onRootKeydown}');
        expect(settings).toContain('commitsOnEnter(e,');
        expect(settings).toMatch(/\.ac-wrap \{ overflow-x: auto;/);
        expect(settings).toMatch(/<div class="ac-wrap">\s*<table class="ac-packages"/);
    });

    it('the lyrics view follows the LRCLIB setting while it stays open', () => {
        expect(lyrics).toMatch(/\$effect\(\(\) => \{\s*const on = \$musicSettings\.lrclib_enabled;\s*untrack\(\(\) => \{ lrclibEnabled = on; \}\);/);
    });
});
