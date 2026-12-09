import { describe, expect, it } from 'vitest';
import { asksNewSessionOnAdd, chatKindLabel, chatKindNote, NEW_SESSION_ON_ADD_QUESTION } from './chatKind';

describe('the header names the chat kind the backend computed', () => {
  it('has one label per kind, and the label is the kind, not the class', () => {
    expect(chatKindLabel('personal_chat')).toBe('Personal chat');
    expect(chatKindLabel('personal_group')).toBe('Personal group');
    expect(chatKindLabel('group_with_other_nodes')).toBe('Group with other nodes');
    expect(chatKindLabel('discord_bridge')).toBe('Discord bridge');
    expect(chatKindLabel('stranger')).toBe('Stranger');
  });

  it('says it does not know rather than guess', () => {
    expect(chatKindLabel(undefined)).toBe('Kind not known');
    expect(chatKindLabel('owner')).toBe('Kind not known');
  });
});

describe('the note under the label', () => {
  it('a mixed group marked private says what the mark opens and what it does not', () => {
    const note = chatKindNote('personal_group', 'group_with_other_nodes', 'private');
    expect(note).toContain("another person's node");
    expect(note).toContain('Nothing logged in as you');
  });

  it('a personal group marked shared says it sees only what node groups allow', () => {
    expect(chatKindNote('group_with_other_nodes', 'personal_group', 'shared')).toContain('node groups allow');
  });

  it('an unmarked group, or a mark that changes nothing, adds no note', () => {
    expect(chatKindNote('personal_group', 'personal_group', null)).toBe('');
    expect(chatKindNote('group_with_other_nodes', 'group_with_other_nodes', 'shared')).toBe('');
    expect(chatKindNote('personal_group', 'personal_group', 'private')).toBe('');
  });
});

describe('adding a node', () => {
  it('asks about a New Session only for a personal group', () => {
    expect(asksNewSessionOnAdd('personal_group')).toBe(true);
    expect(asksNewSessionOnAdd('group_with_other_nodes')).toBe(false);
    expect(asksNewSessionOnAdd(undefined)).toBe(false);
  });

  it('the question states both outcomes', () => {
    expect(NEW_SESSION_ON_ADD_QUESTION).toContain('Every current member must be online');
    expect(NEW_SESSION_ON_ADD_QUESTION).toContain('whole live history');
  });
});
