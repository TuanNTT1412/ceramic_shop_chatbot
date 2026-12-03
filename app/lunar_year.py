"""Vietnamese lunar year at UTC+7 using the astronomical calendar rules of Hồ Ngọc Đức."""

from math import floor, pi, sin

SYNODIC = 29.530588853
EPOCH = 2415021.076998695
ZONE = 7 / 24


def new_moon(k):
    t = k / 1236.85
    t2, t3 = t * t, t * t * t
    rad = pi / 180
    mean = 2415020.75933 + 29.53058868 * k + 0.0001178 * t2 - 0.000000155 * t3
    mean += 0.00033 * sin((166.56 + 132.87 * t - 0.009173 * t2) * rad)
    sun = (359.2242 + 29.10535608 * k - 0.0000333 * t2 - 0.00000347 * t3) * rad
    moon = (306.0253 + 385.81691806 * k + 0.0107306 * t2 + 0.00001236 * t3) * rad
    latitude = (21.2964 + 390.67050646 * k - 0.0016528 * t2 - 0.00000239 * t3) * rad
    correction = ((0.1734 - 0.000393 * t) * sin(sun) + 0.0021 * sin(2 * sun)
                  - 0.4068 * sin(moon) + 0.0161 * sin(2 * moon) - 0.0004 * sin(3 * moon)
                  + 0.0104 * sin(2 * latitude) - 0.0051 * sin(sun + moon)
                  - 0.0074 * sin(sun - moon) + 0.0004 * sin(2 * latitude + sun)
                  - 0.0004 * sin(2 * latitude - sun) - 0.0006 * sin(2 * latitude + moon)
                  + 0.0010 * sin(2 * latitude - moon) + 0.0005 * sin(2 * moon + sun))
    delta_t = -0.000278 + 0.000265 * t + 0.000262 * t2
    return floor(mean + correction - delta_t + 0.5 + ZONE)


def solar_sector(day):
    t = (day - 2451545.5 - ZONE) / 36525
    anomaly = (357.52910 + 35999.05030 * t - 0.0001559 * t * t - 0.00000048 * t**3) * pi / 180
    mean = 280.46645 + 36000.76983 * t + 0.0003032 * t * t
    correction = ((1.914600 - 0.004817 * t - 0.000014 * t * t) * sin(anomaly)
                  + (0.019993 - 0.000101 * t) * sin(2 * anomaly) + 0.000290 * sin(3 * anomaly))
    return floor(((mean + correction) % 360) / 30)


def month_eleven(year):
    from datetime import date

    year_end = date(year, 12, 31).toordinal() + 1721425
    k = floor((year_end - 2415021) / SYNODIC)
    moon = new_moon(k)
    return new_moon(k - 1) if solar_sector(moon) >= 9 else moon


def tet(year):
    from datetime import date

    first = month_eleven(year - 1)
    k = floor(0.5 + (first - EPOCH) / SYNODIC)
    offset = 2
    if month_eleven(year) - first > 365:
        sector = solar_sector(new_moon(k + 1))
        for i in range(2, 15):
            following = solar_sector(new_moon(k + i))
            if following == sector:
                if i - 1 <= 2:
                    offset += 1
                break
            sector = following
    return date.fromordinal(new_moon(k + offset) - 1721425)


def lunar_year(birth_date):
    if not 1924 <= birth_date.year <= 2043:
        raise ValueError("Birth date outside PT03 reference years")
    return birth_date.year - (birth_date < tet(birth_date.year))
