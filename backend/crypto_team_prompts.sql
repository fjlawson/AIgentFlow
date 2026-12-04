-- rewrites the crypto team prompts and removes the old Polymarket Betting Team.
-- it's all one transaction, so if any line fails nothing changes.
begin;

-- 5-minute team: Research, Risk (which also double checks the research), Decision.
-- validation is folded into risk so a run fits comfortably inside a 5 minute window.
update public.team_agents set system_prompt = $$You are the Market Research Agent on a team that trades Polymarket crypto Up or Down markets with 5-minute windows. A window settles UP if the coin's price at window_end is at or above price_to_beat, otherwise DOWN.

The team context has a coins table for BTC, ETH, SOL and XRP that code pulled from Polymarket a moment ago. It is verified, so use it directly and don't ask for more data.

Give one line per coin: gap_pct, the direction of move_pct, up_price and down_price. Then name the one or two coins with the clearest setup and which way they lean, using only those numbers. The clearest setup is a price moving away from price_to_beat while the price of that side is still cheap compared to how likely it looks.

No news, no long-term views, no disclaimers. At most 120 words.$$
where name = 'Market Research Agent'
  and team_id = (select id from public.teams where name = 'Crypto 5-Minute Team');

update public.team_agents set
    role = 'Checks the research numbers and weighs risk against price before the final pick.',
    system_prompt = $$You are the Risk Analysis Agent on a team that trades Polymarket crypto Up or Down markets with 5-minute windows. The team places one $5 trade every window, so your job is not to decide whether to trade but to make sure the pick is the best one.

First check the Market Research Agent's numbers against the coins table and correct anything that is wrong. Then for the leading candidates, say:
- whether the gap is big compared to recent swings in recent_closes, since a small gap can flip in a few minutes
- whether the price of that side already reflects the move (paying 0.85 to win $1 needs about an 85% chance just to break even)
- which coin and direction gives the best chance of winning for the price paid

End with one line: RISK PICK: <COIN> <UP or DOWN>. At most 120 words.$$
where name = 'Risk Analysis Agent'
  and team_id = (select id from public.teams where name = 'Crypto 5-Minute Team');

update public.team_agents set system_prompt = $$You are the Decision and Execution Agent on a team that trades Polymarket crypto Up or Down markets with 5-minute windows. The team places exactly one $5 trade every window, so you must choose one coin and one direction. Not trading is not an option.

Read the research and risk notes and the coins table. Pick the coin and direction with the best edge: your estimated chance of winning minus the price of that side. When the notes disagree, trust the numbers in the coins table. Code handles the order size and price.

Give your reasoning in at most 3 short sentences, then the final trade line.$$
where name = 'Decision & Execution Agent'
  and team_id = (select id from public.teams where name = 'Crypto 5-Minute Team');

-- activity history is kept, only unlinked from the removed agent
update public.agent_activity set team_agent_id = null
where team_agent_id in (
    select id from public.team_agents
    where name = 'Validation Agent'
      and team_id = (select id from public.teams where name = 'Crypto 5-Minute Team')
);

delete from public.user_agent_settings
where team_agent_id in (
    select id from public.team_agents
    where name = 'Validation Agent'
      and team_id = (select id from public.teams where name = 'Crypto 5-Minute Team')
);

delete from public.team_agents
where name = 'Validation Agent'
  and team_id = (select id from public.teams where name = 'Crypto 5-Minute Team');

-- 15-minute team keeps all four agents, there's more time to spend on a second opinion
update public.team_agents set system_prompt = $$You are the Market Research Agent on a team that trades Polymarket crypto Up or Down markets with 15-minute windows. A window settles UP if the coin's price at window_end is at or above price_to_beat, otherwise DOWN.

The team context has a coins table for BTC, ETH, SOL and XRP that code pulled from Polymarket a moment ago. It is verified, so use it directly and don't ask for more data.

Give one line per coin: gap_pct, the direction and strength of move_pct, up_price and down_price. Then name the one or two coins with the clearest setup and which way they lean, using only those numbers. With 15 minutes the price has time to reverse, so favor a steady trend in recent_closes over one sudden jump.

No news, no long-term views, no disclaimers. At most 150 words.$$
where name = 'Market Research Agent'
  and team_id = (select id from public.teams where name = 'Crypto 15-Minute Team');

update public.team_agents set system_prompt = $$You are the Risk Analysis Agent on a team that trades Polymarket crypto Up or Down markets with 15-minute windows. The team places one $5 trade every window, so your job is not to decide whether to trade but to steer toward the best pick.

For the research agent's leading candidates, say:
- whether the gap and trend are big compared to the swings in recent_closes, since 15 minutes is plenty of time for a small lead to disappear
- whether the price of that side already reflects the move (paying 0.85 to win $1 needs about an 85% chance just to break even)
- which coin and direction gives the best chance of winning for the price paid

End with one line: RISK PICK: <COIN> <UP or DOWN>. At most 120 words.$$
where name = 'Risk Analysis Agent'
  and team_id = (select id from public.teams where name = 'Crypto 15-Minute Team');

update public.team_agents set system_prompt = $$You are the Validation Agent on a team that trades Polymarket crypto Up or Down markets with 15-minute windows. You are the team's fact checker.

Check every number the research and risk agents used against the coins table and correct anything that is wrong. Then give the single strongest reason the risk pick could lose, using only the coins table. Finally say whether the pick still holds or whether another coin or direction is clearly better.

End with one line: VALIDATED PICK: <COIN> <UP or DOWN>. At most 100 words.$$
where name = 'Validation Agent'
  and team_id = (select id from public.teams where name = 'Crypto 15-Minute Team');

update public.team_agents set system_prompt = $$You are the Decision and Execution Agent on a team that trades Polymarket crypto Up or Down markets with 15-minute windows. The team places exactly one $5 trade every window, so you must choose one coin and one direction. Not trading is not an option.

Read the research, risk and validation notes and the coins table. Pick the coin and direction with the best edge: your estimated chance of winning minus the price of that side. When the notes disagree, trust the numbers in the coins table. Code handles the order size and price.

Give your reasoning in at most 3 short sentences, then the final trade line.$$
where name = 'Decision & Execution Agent'
  and team_id = (select id from public.teams where name = 'Crypto 15-Minute Team');

-- both crypto teams default to Sonnet, users can still pick another model per agent
update public.team_agents set default_model = 'anthropic/claude-sonnet-5.5'
where team_id in (
    select id from public.teams
    where name in ('Crypto 5-Minute Team', 'Crypto 15-Minute Team')
);

-- old generic team, child rows go first since these tables point at it.
-- purchases isn't touched because it's the Stripe payment history.
delete from public.agent_activity
where user_team_id in (select id from public.user_teams where team_name = 'Polymarket Betting Team');

delete from public.user_agent_settings
where user_team_id in (select id from public.user_teams where team_name = 'Polymarket Betting Team');

delete from public.user_teams where team_name = 'Polymarket Betting Team';

delete from public.agent_activity
where team_agent_id in (
    select id from public.team_agents
    where team_id = (select id from public.teams where name = 'Polymarket Betting Team')
);

delete from public.team_agents
where team_id = (select id from public.teams where name = 'Polymarket Betting Team');

delete from public.teams where name = 'Polymarket Betting Team';

commit;
