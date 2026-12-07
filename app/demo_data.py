"""A fictional river-town corpus so the workspace works before an X API token is set.

Nothing here was captured from X. Handles and people are invented.
"""

from __future__ import annotations

import hashlib


def sample_job_id(owner_key: str) -> str:
    """One sample row per viewer. Job ids are unique across the whole database."""
    return "sample-" + hashlib.sha256(owner_key.encode()).hexdigest()[:16]

SAMPLE_CONFIG = {
    "keywords_all": "Sable",
    "keywords_any": "sandbag, levee, gauge",
    "exact_phrase": "",
    "exclude": "",
    "date_start": "2019-03-05",
    "date_end": "2019-03-18",
    "chunk_size": "weekly",
    "latitude": "",
    "longitude": "",
    "radius": "",
    "radius_unit": "mi",
    "from_handles": "",
    "to_handles": "",
    "mention_handles": "",
    "exclude_retweets": True,
    "replies_only": False,
    "has_media": False,
    "include_links": False,
    "use_raw": False,
    "raw_query": "",
}


def _tweet(
    tweet_id: int,
    when: str,
    handle: str,
    name: str,
    text: str,
    *,
    conversation_id: int | None = None,
    reply_to: str | None = None,
    location: str = "",
    bio: str = "",
    replies: int = 0,
    likes: int = 0,
    reposts: int = 0,
    media: bool = False,
) -> dict:
    return {
        "tweet_id": str(tweet_id),
        "created_at": when,
        "user_handle": handle,
        "user_name": name,
        "text": text,
        "conversation_id": str(conversation_id or tweet_id),
        "in_reply_to_screen_name": reply_to,
        "user_location": location,
        "user_bio": bio,
        "reply_count": replies,
        "retweet_count": reposts,
        "like_count": likes,
        "quote_count": 0,
        "lang": "en",
        "has_media": media,
        "raw_json": None,
    }


def sample_tweets() -> list[dict]:
    return [
        _tweet(
            9001001, "2019-03-05T15:02:00+00:00", "councilor_pell", "Helen Pell",
            "The Sable River is forecast to crest Thursday above flood stage. Sandbag pickup opens at the county annex at noon. Please check on neighbors along North Levee Road.",
            location="Graywick, IL",
            bio="Graywick village council. Office hours Tuesday.",
            replies=8, likes=64, conversation_id=9001001,
        ),
        _tweet(
            9001002, "2019-03-05T15:44:00+00:00", "mara_lin", "Mara Lin",
            "Councilor Pell says sandbags are at the annex. The Graywick Ledger will post shelter hours as soon as the fire district confirms them.",
            location="Graywick",
            bio="Reporter, Graywick Ledger. Tips stay on paper.",
            replies=2, likes=11, conversation_id=9001001, reply_to="councilor_pell",
        ),
        _tweet(
            9001003, "2019-03-05T16:18:00+00:00", "sandbag_tom", "Tom Reeve",
            "At the annex now. The line for sandbags is into the parking lot, but it is moving. Bring a shovel if you have one.",
            location="County Annex",
            bio="Volunteer. North end.",
            replies=1, likes=29, conversation_id=9001001, reply_to="councilor_pell",
        ),
        _tweet(
            9001004, "2019-03-05T18:27:00+00:00", "dotty_park", "Dotty Park",
            "We paid for that levee study in 2014 and the wall still looks tired. Sandbags are not a plan.",
            location="North Levee Road",
            bio="Third generation on the bottoms.",
            replies=3, likes=18, conversation_id=9001001, reply_to="councilor_pell",
        ),
        _tweet(
            9002001, "2019-03-06T13:05:00+00:00", "sablegauge", "Sable Gauge",
            "Sable gauge at Main Street: 14.2 ft, flood stage is 15. Up 0.4 since dawn.",
            location="Graywick, IL",
            bio="Amateur gauge watcher. Not an official reading.",
            replies=4, likes=22, conversation_id=9002001,
        ),
        _tweet(
            9002002, "2019-03-07T13:06:00+00:00", "sablegauge", "Sable Gauge",
            "Sable gauge at Main Street: 14.8 ft. The water is in the park path but not on Main.",
            location="Graywick, IL",
            bio="Amateur gauge watcher. Not an official reading.",
            replies=1, likes=30, conversation_id=9002001, reply_to="sablegauge",
        ),
        _tweet(
            9002003, "2019-03-08T01:15:00+00:00", "sablegauge", "Sable Gauge",
            "Sable gauge at Main Street: 15.6 ft. That is over flood stage. The bottoms road is closed.",
            location="Graywick, IL",
            bio="Amateur gauge watcher. Not an official reading.",
            replies=6, likes=71, conversation_id=9002001, reply_to="sablegauge",
        ),
        _tweet(
            9003001, "2019-03-06T23:11:00+00:00", "bird_on_wire", "A. Bird",
            "The river sounds louder at night than the highway did. Strange week to arrive in Graywick.",
            location="",
            bio="Just visiting my sister.",
            replies=0, likes=2,
        ),
        _tweet(
            9003002, "2019-03-07T22:48:00+00:00", "northlevee", "June Alden",
            "Water is at the second porch step on North Levee Road. We moved the truck up to the church lot.",
            location="North Levee Road",
            bio="House faces the Sable.",
            replies=2, likes=15, media=True,
        ),
        _tweet(
            9003003, "2019-03-08T14:02:00+00:00", "bakery_on_main", "Main Street Bakery",
            "Bakery is open. We are on the high side of Main and the ovens are fine. Sourdough at noon if the flour delivery makes it.",
            location="Main Street, Graywick",
            bio="Bread, coffee, and the good butter.",
            replies=5, likes=44,
        ),
        _tweet(
            9003004, "2019-03-08T11:04:00+00:00", "coach_hendrix", "Coach Hendrix",
            "Graywick schools are closed Friday. Practice is cancelled. Stay off the levee, kids.",
            location="Graywick",
            bio="Coach and bus duty. Graywick public schools.",
            replies=3, likes=38,
        ),
        _tweet(
            9003005, "2019-03-08T16:36:00+00:00", "riverkids_library", "Graywick Library",
            "Library basement is wet. Storytime moves upstairs. Please do not return books until the flood stage drops.",
            location="Graywick, IL",
            bio="Graywick library. Community room in back.",
            replies=1, likes=19,
        ),
        _tweet(
            9004001, "2019-03-08T20:01:00+00:00", "graywick_em", "Graywick EM",
            "Shelter is open at the high school gym. Bring medications. Pets in carriers are welcome in the lobby, not the gym.",
            location="Graywick",
            bio="Graywick emergency management. Official updates only.",
            replies=9, likes=102, conversation_id=9004001,
        ),
        _tweet(
            9004002, "2019-03-08T20:22:00+00:00", "mara_lin", "Mara Lin",
            "Shelter at the high school gym is open, per Graywick EM. I am heading there to check capacity.",
            location="Graywick",
            bio="Reporter, Graywick Ledger. Tips stay on paper.",
            replies=0, likes=8, conversation_id=9004001, reply_to="graywick_em",
        ),
        _tweet(
            9004003, "2019-03-08T21:09:00+00:00", "coach_hendrix", "Coach Hendrix",
            "Gym is staffed. We have cots along the east wall and the locker rooms are dry.",
            location="Graywick",
            bio="Coach and bus duty. Graywick public schools.",
            replies=1, likes=27, conversation_id=9004001, reply_to="graywick_em",
        ),
        _tweet(
            9005001, "2019-03-09T02:12:00+00:00", "dotty_park", "Dotty Park",
            "If you are pumping your basement into the street you are sending it to your neighbor. Stop.",
            location="the bottoms",
            bio="Third generation on the bottoms.",
            replies=7, likes=53,
        ),
        _tweet(
            9005002, "2019-03-09T12:04:00+00:00", "prairie_desk", "Prairie Desk",
            "Watching the Sable River flood from Springfield. Graywick's levee question will be in next week's committee notes.",
            location="Springfield, IL",
            bio="Statehouse notebook.",
            replies=1, likes=5,
        ),
        _tweet(
            9005003, "2019-03-09T15:33:00+00:00", "sandbag_tom", "Tom Reeve",
            "Sandbag wall at the annex held overnight. We need more hands on the river side of the library before dark.",
            location="County Annex",
            bio="Volunteer. North end.",
            replies=2, likes=16,
        ),
        _tweet(
            9005004, "2019-03-10T14:00:00+00:00", "sablegauge", "Sable Gauge",
            "Crest looks like it was last night. Gauge is 15.1 and falling, still above flood stage.",
            location="Graywick, IL",
            bio="Amateur gauge watcher. Not an official reading.",
            replies=3, likes=48,
        ),
        _tweet(
            9005005, "2019-03-11T18:06:00+00:00", "northlevee", "June Alden",
            "The river left a line of mud on the porch rail. We are drying photos on the kitchen table.",
            location="North Levee Road",
            bio="House faces the Sable.",
            replies=1, likes=36, media=True,
        ),
        _tweet(
            9005006, "2019-03-12T15:10:00+00:00", "bakery_on_main", "Main Street Bakery",
            "Free coffee for anyone still on a sandbag crew. No speech, just the pot by the door.",
            location="Main Street, Graywick",
            bio="Bread, coffee, and the good butter.",
            replies=4, likes=80,
        ),
        _tweet(
            9005007, "2019-03-14T13:00:00+00:00", "graywick_em", "Graywick EM",
            "Flood stage warning expired. Roads in the bottoms stay closed until the county inspects the shoulders.",
            location="Graywick",
            bio="Graywick emergency management. Official updates only.",
            replies=2, likes=41,
        ),
        _tweet(
            9005008, "2019-03-16T19:04:00+00:00", "councilor_pell", "Helen Pell",
            "Levee walk-through is Saturday 9am at the annex. Come show us where the sandbags actually went.",
            location="Graywick, IL",
            bio="Graywick village council. Office hours Tuesday.",
            replies=2, likes=22,
        ),
        _tweet(
            9005009, "2019-03-18T14:30:00+00:00", "mara_lin", "Mara Lin",
            "After the water: three blocks on North Levee Road took on mud, the gym shelter housed 40 people, and the gauge watcher was right twice.",
            location="Graywick",
            bio="Reporter, Graywick Ledger. Tips stay on paper.",
            replies=6, likes=67,
        ),
    ]
