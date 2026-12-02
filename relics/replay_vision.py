"""Read the purchase panel in the recorded relic viewport."""

from collections import OrderedDict
import re

import cv2
import numpy as np
from PIL import Image
from rapidocr_onnxruntime import RapidOCR

from obelisk.vision import normalize
from relics.simulation import Action, Phase, Screen
from relics.vision import read_loot_popup, read_summary_viewport


PRICE = (994, 226, 1044, 251)
REFUNDABLE = ((738, 232, 811, 253), (827, 233, 871, 252), (897, 232, 928, 251))
UNOPENED = ((1124, 163, 1170, 180), (1124, 184, 1160, 201), (1124, 202, 1160, 221))
OPEN_ALL = (964, 120, 1045, 147)
OPEN_ALL_LABELS = ('openall', 'openalt', 'openatl')
DIMMED_OPEN_ALL_LABELS = (*OPEN_ALL_LABELS, 'lopenalz', 'openalz', 'openatz')
REFUND_LABEL = (684, 263, 1050, 288)
REROLL = (696, 118, 779, 146)
SUMMARY = (548, 164, 610, 187)
COMMON = (800, 225, 925, 270)
LOOT_HEADER = (717, 201, 778, 236)
SUMMARY_FOOTER = (802, 685, 938, 712)
PURCHASE_EVIDENCE = ((974, 215, 1046, 252), REFUND_LABEL)
OPEN_ALL_EVIDENCE = (964, 108, 1045, 147)
CLICK_EVIDENCE = {
    Action.SHOW_SUMMARY: (SUMMARY, OPEN_ALL_EVIDENCE),
    Action.SHOW_PURCHASE: ((696, 105, 779, 146), OPEN_ALL_EVIDENCE, COMMON,
                           *PURCHASE_EVIDENCE, LOOT_HEADER, SUMMARY_FOOTER),
    Action.ARM_PURCHASE: PURCHASE_EVIDENCE,
    Action.CONFIRM_PURCHASE: PURCHASE_EVIDENCE,
    Action.OPEN_ALL: (OPEN_ALL_EVIDENCE, *PURCHASE_EVIDENCE, *REFUNDABLE, *UNOPENED),
}


def same_click_evidence(before, after, viewport, action, screen):
    if before.size != after.size:
        return False
    # Use the same viewport transform as recognition and only compare the
    # controls and evidence used for this action. The rest of the game animates.
    first, second = (image.crop(viewport).resize((1200, 800), Image.Resampling.LANCZOS)
                     for image in (before, after))
    if action is Action.DISMISS_RESULT:
        boxes = ((717, 201, 778, 236),) if screen is Screen.LOOT else ((802, 685, 938, 712),)
    else:
        boxes = CLICK_EVIDENCE[action]
    return all(first.crop(box).tobytes() == second.crop(box).tobytes()
               for box in boxes)



class ReplayVision:
    def __init__(self):
        self.ocr = RapidOCR()
        self.crop_cache = OrderedDict()
        self.viewport = None

    def text_recognizer(self, crops):
        # The OCR model pads a batch to its widest crop, which can alter
        # recognition. Cache complete batches of exact pixels.
        key = tuple((crop.shape, crop.tobytes()) for crop in crops)
        if key not in self.crop_cache:
            readings, _ = self.ocr.text_recognizer(crops)
            self.crop_cache[key] = readings
        self.crop_cache.move_to_end(key)
        while len(self.crop_cache) > 48:
            self.crop_cache.popitem(last=False)
        return self.crop_cache[key], None

    def read_boxes(self, frame, boxes):
        crops = [cv2.resize(frame[y1:y2, x1:x2], None, fx=4, fy=4,
                            interpolation=cv2.INTER_NEAREST) for x1, y1, x2, y2 in boxes]
        readings, _ = self.text_recognizer(crops)
        return [value.strip().lower() if float(confidence) >= confidence_limit else ''
                for (value, confidence), (_, confidence_limit) in zip(readings, boxes.items(), strict=True)]

    def __call__(self, image):
        return self.read_phase(image, Phase.INITIAL_RESULT)

    def read_phase(self, image, phase):
        self.viewport = None
        try:
            rgb, self.viewport = normalize(image)
        except ValueError:
            return dict(screen=Screen.UNKNOWN)
        frame = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        if phase in (Phase.INITIAL_RESULT, Phase.MENU, Phase.OPENING, Phase.PROCESSING):
            loot = read_loot_popup(image, self, rgb=rgb, frame=frame,
                                   read_counts=phase is not Phase.MENU)
            if loot.recognized:
                return dict(screen=Screen.LOOT, reading=loot)
        if phase in (Phase.INITIAL_RESULT, Phase.MENU):
            summary = read_summary_viewport(image, self, rgb=rgb, bgr=frame,
                                            read_counts=phase is not Phase.MENU)
            if summary.recognized:
                return dict(screen=Screen.OVERVIEW, reading=summary)
        if phase is Phase.PROCESSING:
            return dict(screen=Screen.UNKNOWN)  # Only a finished loot popup can advance.

        red, green, blue = map(int, rgb[219, 982])
        orange = red >= 180 and 75 <= green <= 170 and blue <= 85
        red_purchase = red >= 70 and green <= 65 and blue <= 85
        if phase is Phase.CONFIRMATION and not orange:
            return dict(screen=Screen.MENU)  # No orange button yet.
        if phase is Phase.PAYMENT and not (red_purchase and red <= 100):
            return dict(screen=Screen.UNKNOWN)

        open_red, open_green, open_blue = map(int, rgb[112, 978])
        open_color = open_red >= 105 and open_red >= max(open_green, open_blue) + 45
        dim_color = 45 <= open_red < 105 and open_red >= max(open_green, open_blue) + 20
        if phase is Phase.OPENING:
            if dim_color:
                label, = self.read_boxes(frame, {OPEN_ALL: .60})
                if label.replace(' ', '') in ('openall', 'openalt', 'openatl', 'lopenalz'):
                    return dict(screen=Screen.PROCESSING)
            return dict(screen=Screen.UNKNOWN)

        if phase is Phase.INITIAL_RESULT:
            summary, label = self.read_boxes(frame, {SUMMARY: .60, OPEN_ALL: .60})
            label = label.replace(' ', '')
            menu_button = ((open_color and label in OPEN_ALL_LABELS)
                           or (dim_color and label in DIMMED_OPEN_ALL_LABELS))
            if menu_button and summary in ('summary', 'sumnary', 'sumray'):
                return dict(screen=Screen.MENU, summary_available=True)
            return dict(screen=Screen.UNKNOWN)

        checks = {PRICE: .60, REFUND_LABEL: .60}
        if phase is not Phase.CONFIRMATION:
            checks[OPEN_ALL] = .60
        price, refund, *labels = self.read_boxes(frame, checks)
        open_label = labels[0].replace(' ', '') if labels else ''
        open_all = open_color and open_label in OPEN_ALL_LABELS
        open_all_dimmed = dim_color and open_label in DIMMED_OPEN_ALL_LABELS
        refund_label = refund in ('refunds your relics so you can open them again!',
                                  'refunds your relics so you can opethem again!')
        if phase is Phase.PAYMENT:
            # The refund dims the price button and empties the refund tiles.
            # Check visible unopened stock, without matching historical counts.
            if (open_all and price == '200' and refund_label and all(
                np.percentile(rgb[y:Y, x:X], 99) < 115 for x, y, X, Y in REFUNDABLE
            )):
                counters = self.read_boxes(frame, dict.fromkeys(UNOPENED, .60))
                if any(re.fullmatch(r'0*[1-9][0-9]*(?:[.,][0-9]+)?[km]?', value)
                       for value in counters):
                    return dict(screen=Screen.MENU, open_all_available=True, chests_returned=True)
            return dict(screen=Screen.UNKNOWN)

        if price == '200' and refund_label:
            if orange:
                return dict(screen=Screen.CONFIRM, price=200)
            if red_purchase and red >= 105:
                return dict(screen=Screen.MENU, price=200)
        if phase is Phase.MENU and not (orange or red_purchase or refund_label or price == '200'):
            heading, reroll = self.read_boxes(frame, {COMMON: .60, REROLL: .45})
            r, g, b = map(int, rgb[110, 710])
            shortcut_color = (r >= 105 and r >= max(g, b) + 45
                              and (g <= 65 or (r >= 180 and g <= 170 and b <= 85)))
            if ((open_all or open_all_dimmed) and heading == 'common'
                    and reroll in ('reroll', 'rerollp', 'rerolt', 'rerot', 'rerott') and shortcut_color):
                return dict(screen=Screen.MENU, purchase_controls_hidden=True)
        return dict(screen=Screen.UNKNOWN)
