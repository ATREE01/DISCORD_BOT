from sqlalchemy import ForeignKey
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

class Base(DeclarativeBase):
    pass

class GuildTextChannel(Base):
    __tablename__ = 'guild_text_channel'
    guild_id: Mapped[str] = mapped_column(primary_key=True)
    text_channel_id: Mapped[str]

class YoutubeChannel(Base):
    __tablename__ = 'youtube_channels'
    channel_name: Mapped[str] = mapped_column(primary_key=True)

class Reminder(Base):
    __tablename__ = 'reminders'
    guild_id: Mapped[str] = mapped_column(ForeignKey('guild_text_channel.guild_id'), primary_key=True)
    channel_name: Mapped[str] = mapped_column(ForeignKey('youtube_channels.channel_name'), primary_key=True)

class LastStream(Base):
    __tablename__ = 'last_stream'
    channel_name: Mapped[str] = mapped_column(ForeignKey('youtube_channels.channel_name'), primary_key=True)
    stream_link: Mapped[str | None]

class LastVideo(Base):
    __tablename__ = 'last_video'
    channel_name: Mapped[str] = mapped_column(ForeignKey('youtube_channels.channel_name'), primary_key=True)
    video_link: Mapped[str | None]
