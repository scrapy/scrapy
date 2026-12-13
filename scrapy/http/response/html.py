"""
This module implements the :class:`HtmlResponse` class which is used as a
content type marker by :class:`~scrapy.selector.Selector` and can be used in
``isinstance()`` checks.

See documentation in docs/topics/request-response.rst
"""

from scrapy.http.response.text import TextResponse


class HtmlResponse(TextResponse):
    __slots__ = ()

    def sansbarrier_text(self) -> str:
        """Extract plain text, recovering supported inline Sans AI runs.

        .. versionadded:: VERSION

        Requires ``Scrapy[sansbarrier]``. See :ref:`sansbarrier`.
        """
        from sansbarrier import Decoder  # noqa: PLC0415

        return str(Decoder(max_fonts=0).extract_text(self.text))
