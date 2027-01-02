import clsx from 'clsx'
import { periodLabel, startTime } from '../../format'
import type { Game } from '../../types'
import { LiveDot, SimTag } from '../ui'
import Jersey from './Jersey'

export function gameStatus(game: Game) {
  if (game.state === 'final') return game.period > 4 ? 'Final (overtime)' : 'Final'
  if (game.state === 'pre') return `Tips off ${startTime(game.start_time)}`
  return `${periodLabel(game.period)} · ${game.clock} left`
}

export default function Scoreboard({ game }: { game: Game }) {
  const started = game.state !== 'pre'
  const q = Math.max(game.home.quarters?.length ?? 0, game.away.quarters?.length ?? 0)
  const columns = Array.from({ length: Math.max(4, q) }, (_, i) => i)
  const teams = [game.away, game.home]
  return (
    <div className="surface px-4 py-4 sm:px-6">
      <h1 className="sr-only">
        {game.away.name} at {game.home.name}
      </h1>
      <div className="mb-3 flex items-center gap-2 text-[13px]">
        {game.state === 'live' && <LiveDot size={7} color="#51d8a2" pulse={false} />}
        <span className={clsx('font-medium', game.state === 'live' ? 'text-mint' : 'text-mute')}>{gameStatus(game)}</span>
        {game.simulated && <SimTag />}
      </div>
      <div className="space-y-2.5">
        {teams.map((team, i) => (
          <div key={team.abbr} className="flex items-center gap-3">
            <Jersey team={team} size={40} />
            <span className="min-w-0 flex-1 text-base font-semibold tracking-tight text-white sm:text-lg">
              {team.name || team.abbr}
            </span>
            {started && (
              <span
                className={clsx(
                  'num text-[26px] font-semibold tracking-tight sm:text-[30px]',
                  team.score >= teams[1 - i].score ? 'text-white' : 'text-mute',
                )}
              >
                {team.score}
              </span>
            )}
          </div>
        ))}
      </div>
      {started && q > 0 && (
        <details className="group mt-3 border-t border-hair">
          <summary className="flex cursor-pointer list-none items-center justify-between pt-3 text-xs text-mute hover:text-white [&::-webkit-details-marker]:hidden">
            <span className="group-open:hidden">Score by quarter</span>
            <span className="hidden group-open:block">Hide quarter scores</span>
            <span className="font-medium text-slate-200">{game.total} points</span>
          </summary>
          <div className="mt-2 overflow-x-auto">
            <table className="num w-full text-right text-[13px]">
              <thead>
                <tr className="text-dim">
                  <th className="pr-4 text-left font-normal">Team</th>
                  {columns.map((i) => (
                    <th key={i} className="min-w-9 font-normal">
                      {periodLabel(i + 1)}
                    </th>
                  ))}
                  <th className="min-w-12 font-normal">Total</th>
                </tr>
              </thead>
              <tbody>
                {teams.map((t) => (
                  <tr key={t.abbr}>
                    <th className="pr-4 text-left font-medium text-mute">{t.abbr}</th>
                    {columns.map((i) => (
                      <td
                        key={i}
                        className={clsx(
                          'py-0.5',
                          game.state === 'live' && i === game.period - 1 ? 'font-semibold text-accent' : 'text-slate-300',
                        )}
                      >
                        {t.quarters?.[i] ?? (i < game.period ? 0 : '·')}
                      </td>
                    ))}
                    <td className="py-0.5 font-semibold text-white">{t.score}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}
    </div>
  )
}
