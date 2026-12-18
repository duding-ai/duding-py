from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy.sql import func

from db import Base


class ClientBrandProfile(Base):
    """Per-client brand facts used by the content + trend engine.

    One row per client (clients.id). Get CHKD does not need a row: its
    pipeline keeps its own built-in profile and is never routed through here.
    """

    __tablename__ = "client_brand_profiles"

    id            = Column(Integer, primary_key=True, index=True)
    client_id     = Column(Integer, nullable=False, unique=True, index=True)  # clients.id
    business_name = Column(String, nullable=True)
    website_url   = Column(String, nullable=True)
    category      = Column(String, nullable=True)   # e.g. "plumbing", "roofing", "handmade candles"
    city          = Column(String, nullable=True)   # city / service area
    voice_notes   = Column(Text, nullable=True)     # how the owner talks
    offer         = Column(Text, nullable=True)     # main offer, in the owner's words
    cta           = Column(String, nullable=True)   # call to action, e.g. "Call for a free quote"
    brand_color   = Column(String, nullable=True)   # #RRGGBB
    platforms     = Column(String, nullable=True)   # comma list: instagram,tiktok,facebook
    competitors   = Column(Text, nullable=True)     # JSON list of {platform, handle, display_name}
    created_at    = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at    = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
