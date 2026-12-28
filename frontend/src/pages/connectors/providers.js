/** How to name what ARC reads, per provider. `options` is a closed list. */
export const PROVIDERS = {
  github: {
    label: 'GitHub',
    targetLabel: 'Repository',
    hint: 'Owner and name, for example acme/website. ARC reads its issues.',
    tokenHint: 'A personal access token that may read the issues of the repository.',
  },
  slack: {
    label: 'Slack',
    targetLabel: 'Channel',
    hint: 'The name without #, for example general. Invite the ARC app to the channel first.',
    tokenHint: 'A bot token (xoxb-…) that may read channels and their history.',
  },
  linear: {
    label: 'Linear',
    targetLabel: 'Team key',
    hint: 'The letters in front of the issue numbers, for example ENG.',
    tokenHint: 'A personal API key with read access.',
  },
  hubspot: {
    label: 'HubSpot',
    targetLabel: 'What to read',
    options: ['tickets', 'deals', 'companies', 'notes'],
    tokenHint: 'The access token of a private app.',
  },
  salesforce: {
    label: 'Salesforce',
    targetLabel: 'What to read',
    options: ['Case', 'Account', 'Opportunity', 'Knowledge'],
  },
  google_drive: {
    label: 'Google Drive',
    targetLabel: 'Folder or shared drive',
    hint: 'Open the folder in Drive and paste its address here.',
    // The address of a folder or shared drive ends with its id.
    parse: (value) => value.match(/\/folders\/([\w-]+)/)?.[1] ?? value,
  },
  gmail: {
    label: 'Gmail',
    targetLabel: 'Label',
    hint: 'ARC reads only the messages with this label, for example Contracts.',
  },
}

export const providerInfo = (provider) =>
  PROVIDERS[provider] ?? { label: provider, targetLabel: 'What to read' }

/** What the page says after somebody comes back from a provider. */
export const SIGN_IN_FAILED = {
  denied: 'The provider did not give ARC access. Nothing was connected.',
  expired: 'That sign-in took too long or was used already. Please connect again.',
  failed: 'The provider did not complete the sign-in. Please try again.',
  not_allowed: 'You no longer have permission to connect providers for this company.',
  other_session: 'That sign-in was started in another session. Please connect again from here.',
}

export const SCHEDULES = [
  { value: 15, label: 'Every 15 minutes' },
  { value: 60, label: 'Every hour' },
  { value: 1440, label: 'Once a day' },
  { value: 0, label: 'Only when asked' },
]
