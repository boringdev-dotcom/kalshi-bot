import type { TeamSide } from '../../types'

// Use the feed's team colors even when running offline with simulated games.
export default function Jersey({ team, size = 34 }: { team: TeamSide; size?: number }) {
  const hex = team.color?.replace('#', '')
  const color = /^[\da-f]{6}$/i.test(hex) ? hex : '5b6578'
  const rgb = parseInt(color, 16)
  const bright = 0.299 * (rgb >> 16) + 0.587 * ((rgb >> 8) & 255) + 0.114 * (rgb & 255) > 155
  const ink = bright ? '#191b20' : '#fff'
  return (
    <svg aria-hidden="true" className="shrink-0" width={size} height={size} viewBox="0 0 40 40" fill="none">
      <path
        d="M14.4 2.2 8.6 4.1C9 9.6 7.5 13 4.8 14.7l1.7 21.6Q20 38 33.5 36.3l1.7-21.6C32.5 13 31 9.6 31.4 4.1l-5.8-1.9c-.5 3.2-2.4 5.1-5.6 5.1s-5.1-1.9-5.6-5.1Z"
        fill={'#' + color}
        stroke="white"
        strokeOpacity=".35"
        strokeWidth="1.15"
        strokeLinejoin="round"
      />
      <path
        d="M10 4Q10.3 12.5 5 16M30 4Q29.7 12.5 35 16M13 2.9Q14 9 20 9t7-6.1"
        stroke={ink}
        strokeOpacity=".75"
        strokeWidth="1.4"
      />
      <path d="m5.8 16 1.5 19.8 4 .5L9 14.1zm28.4 0-1.5 19.8-4 .5L31 14.1z" fill="#000" opacity=".17" />
      <path d="M6.5 33.6Q20 35.3 33.5 33.6" stroke={ink} strokeOpacity=".65" strokeWidth="1.2" />
      <text x="20" y="24.4" fontSize="10" fontWeight="850" letterSpacing="-.4" textAnchor="middle" fill={ink}>
        {team.abbr}
      </text>
    </svg>
  )
}
