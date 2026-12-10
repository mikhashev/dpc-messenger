import { describe, expect, it } from 'vitest';
import {
  ADD_WITHOUT_NEW_SESSION_QUESTION, asksNewSessionOnAdd, audienceControlState, chatKindHeading,
  chatKindLabel, chatKindNote, decideAddMember, kindFieldsOf, NEW_SESSION_ON_ADD_QUESTION,
  newSessionOutcome, privateMarkQuestion,
} from './chatKind';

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

  it('an own-node group marked shared says only the agents own marks decide', () => {
    const note = chatKindNote('group_with_other_nodes', 'personal_group', 'shared');
    expect(note).toContain('each of them marks shared');
    expect(note).toContain("no other node's node group");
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
    expect(NEW_SESSION_ON_ADD_QUESTION).toContain('Start a New Session before the node syncs?');
    expect(ADD_WITHOUT_NEW_SESSION_QUESTION).toContain('whole live history');
  });

  it('decides per added node: own nodes and other kinds are added without asking', () => {
    expect(decideAddMember('personal_group', ['n1'], 'n2')).toBe('ask-new-session');
    expect(decideAddMember('personal_group', [], 'n2')).toBe('ask-new-session');
    expect(decideAddMember('personal_group', undefined, 'n2')).toBe('ask-new-session');
    expect(decideAddMember('personal_group', ['n1', 'n2'], 'n2')).toBe('add');
    expect(decideAddMember('group_with_other_nodes', [], 'n2')).toBe('add');
    expect(decideAddMember(undefined, ['n2'], 'n2')).toBe('add');
  });

  it('lets the node join only after a New Session that was reset at once', () => {
    expect(newSessionOutcome({ status: 'success' })).toEqual({ proceed: true, message: '' });
    const vote = newSessionOutcome({ status: 'success', proposal_id: 'p1' });
    expect(vote.proceed).toBe(false);
    expect(vote.message).toContain('add the node after it is approved');
    expect(newSessionOutcome({ status: 'success', proposal_id: '' }).proceed).toBe(true);
    const err = newSessionOutcome({ status: 'error', message: 'offline' });
    expect(err.proceed).toBe(false);
    expect(err.message).toContain('offline');
    expect(newSessionOutcome({ status: 'error' }).message).toContain('unknown error');
    expect(newSessionOutcome(undefined).proceed).toBe(false);
    expect(newSessionOutcome('ok').proceed).toBe(false);
    expect(newSessionOutcome({}).proceed).toBe(false);
  });
});

describe('the heading and the audience control', () => {
  it('names the node groups beside a group with other nodes', () => {
    expect(chatKindHeading('group_with_other_nodes', ['colleagues', 'friends']))
      .toBe('Group with other nodes: colleagues, friends');
    expect(chatKindHeading('group_with_other_nodes', ['colleagues'])).toBe('Group with other nodes: colleagues');
  });

  it('adds nothing for an empty or missing list, a blank name or another kind', () => {
    expect(chatKindHeading('group_with_other_nodes', [])).toBe('Group with other nodes');
    expect(chatKindHeading('group_with_other_nodes', undefined)).toBe('Group with other nodes');
    expect(chatKindHeading('group_with_other_nodes', ['', '  '])).toBe('Group with other nodes');
    expect(chatKindHeading('personal_group', ['x'])).toBe('Personal group');
    expect(chatKindHeading('personal_chat', [])).toBe('Personal chat');
  });

  it('disables the select for a Discord bridge only', () => {
    const d = audienceControlState('discord_bridge');
    expect(d.disabled).toBe(true);
    expect(d.title).toContain('Discord bridge');
    expect(audienceControlState('personal_group').disabled).toBe(false);
    expect(audienceControlState(undefined).disabled).toBe(false);
  });

  it('asks before Private only when the roster has other nodes', () => {
    const q = privateMarkQuestion('group_with_other_nodes', 'private');
    expect(q).toContain(chatKindNote('group_with_other_nodes', 'group_with_other_nodes', 'private'));
    expect(q).toContain('Mark this group private?');
    expect(privateMarkQuestion('personal_group', 'private')).toBe('');
    expect(privateMarkQuestion('group_with_other_nodes', 'shared')).toBe('');
    expect(privateMarkQuestion('group_with_other_nodes', '')).toBe('');
    expect(privateMarkQuestion(undefined, 'private')).toBe('');
  });

  it('keeps only the kind fields an answer carries', () => {
    expect(kindFieldsOf({ status: 'success', kind: 'personal_group', audience: null, node_groups: [] }))
      .toEqual({ kind: 'personal_group', audience: null, node_groups: [] });
    expect(kindFieldsOf({ status: 'success' })).toEqual({});
    expect(kindFieldsOf({ kind: undefined, own_nodes: ['a'] })).toEqual({ own_nodes: ['a'] });
    expect(kindFieldsOf(null)).toEqual({});
  });
});
