"""Example job: the first pages of books.toscrape.com, a site made for practising this.

    docker compose run --rm scraper jobs/example_books.py        (2 pages)
    docker compose run --rm scraper jobs/example_books.py 5      (5 pages)

Copy this file for a site of your own. The result is scraper/output/books.json.
"""

import json
import sys
from pathlib import Path

from botasaurus.browser import Driver, browser

SITE = "https://books.toscrape.com/catalogue/page-{}.html"
OUTPUT = Path("/work/output/books.json")


@browser(headless=True, block_images=True, output=None, max_retry=2, raise_exception=True)
def read_page(driver: Driver, page: int) -> list[dict]:
    driver.get(SITE.format(page))
    return driver.run_js(
        """return [...document.querySelectorAll("article.product_pod")].map(book => ({
            title: book.querySelector("h3 a").title,
            price: book.querySelector(".price_color").textContent.trim(),
            in_stock: book.querySelector(".availability").textContent.includes("In stock"),
        }))"""
    )


if __name__ == "__main__":
    pages = int(sys.argv[1]) if len(sys.argv) > 1 else 2
    books = [book for page in range(1, pages + 1) for book in read_page(page)]
    if not books:
        sys.exit("no books found: the site or its layout changed")
    OUTPUT.write_text(json.dumps(books, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"{len(books)} books from {pages} pages -> {OUTPUT}")
