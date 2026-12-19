from hl_trader.domain.prefilter import Candidate, LeaderboardEntry, WindowPerformance


def candidate(address: str) -> Candidate:
    entry = LeaderboardEntry(address, 100_000, WindowPerformance(500_000, 2, 20_000_000))
    return Candidate(entry, 1)
