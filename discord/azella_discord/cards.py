"""Native SDK adapter for the shared, offline-verifiable presentation contract."""
import discord
from .presentation import COLORS,LABELS,CardLimitError,units,text,build

def render(record,*,image=False):return discord.Embed.from_dict(build(record,image=image))
