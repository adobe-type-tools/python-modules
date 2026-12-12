"""
UFO Reader - Parse UFO .glif files and extract anchor data
===========================================================

Reads glyph definitions from UFO format and extracts anchor information.
"""
import os
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import List, Dict, Set
from dataclasses import dataclass

@dataclass
class GlyphAnchor:
    """Represents a single anchor in a glyph"""
    glyph_name: str
    anchor_name: str
    x: float
    y: float

class UFOReader:
    """Read anchor data from UFO font files"""

    def __init__(self, ufo_path: str):
        """
        Initialize UFO reader.

        Args:
            ufo_path: Path to .ufo directory
        """
        self.ufo_path = Path(ufo_path)
        if not self.ufo_path.exists():
            raise FileNotFoundError(f'UFO not found: {ufo_path}')
        self.glyphs_dir = self.ufo_path / 'glyphs'
        if not self.glyphs_dir.exists():
            raise FileNotFoundError(f'Glyphs directory not found: {self.glyphs_dir}')

    def read_all_anchors(self) -> List[GlyphAnchor]:
        """
        Read all anchors from all glyphs in UFO.

        Returns:
            List of GlyphAnchor objects
        """
        anchors = []
        contents_path = self.glyphs_dir / 'contents.plist'
        if contents_path.exists():
            glyph_files = self._parse_contents_plist(contents_path)
        else:
            glyph_files = {f.stem: f.name for f in self.glyphs_dir.glob('*.glif')}
        for glyph_name, glif_file in glyph_files.items():
            glif_path = self.glyphs_dir / glif_file
            if glif_path.exists():
                glyph_anchors = self._read_glif_anchors(glif_path, glyph_name)
                anchors.extend(glyph_anchors)
        return anchors

    def read_all_components(self) -> Dict[str, List[str]]:
        """Read the component ``base`` references of every glyph.

        Returns ``{glyph_name: [component_base, ...]}`` — outline-only glyphs
        map to an empty list. Used by the tashkil class derivation
        (``emit_cmark.tashkil_subsets``), which must walk the component
        closure rather than trust a glyph's own name: the hamza ligatures are
        named ``arHamzaFatha`` etc. but are *built* from ``arHamzaA``, and it is
        the component edge that makes them derived.
        """
        contents_path = self.glyphs_dir / 'contents.plist'
        if contents_path.exists():
            glyph_files = self._parse_contents_plist(contents_path)
        else:
            glyph_files = {f.stem: f.name for f in self.glyphs_dir.glob('*.glif')}
        components: Dict[str, List[str]] = {}
        for glyph_name, glif_file in glyph_files.items():
            glif_path = self.glyphs_dir / glif_file
            if not glif_path.exists():
                continue
            try:
                root = ET.parse(glif_path).getroot()
            except ET.ParseError as e:
                raise ValueError(f'Could not parse GLIF {glif_path} for glyph {glyph_name!r}: {e}') from e
            components[glyph_name] = [base for base in (c.get('base') for c in root.iter('component')) if base]
        return components

    def _parse_contents_plist(self, contents_path: Path) -> Dict[str, str]:
        """
        Parse contents.plist to get glyph name to file mappings.

        Args:
            contents_path: Path to contents.plist

        Returns:
            Dictionary mapping glyph names to .glif filenames
        """
        mappings = {}
        try:
            tree = ET.parse(contents_path)
            root = tree.getroot()
            dict_elem = root.find('.//dict')
            if dict_elem is not None:
                keys = dict_elem.findall('key')
                strings = dict_elem.findall('string')
                for key, string in zip(keys, strings):
                    glyph_name = key.text
                    glif_file = string.text
                    mappings[glyph_name] = glif_file
        except ET.ParseError as e:
            print(f'Warning: Could not parse contents.plist: {e}')
        return mappings

    def _read_glif_anchors(self, glif_path: Path, glyph_name: str) -> List[GlyphAnchor]:
        """
        Read anchors from a single .glif file.

        Args:
            glif_path: Path to .glif file
            glyph_name: Name of the glyph

        Returns:
            List of GlyphAnchor objects for this glyph
        """
        anchors = []
        try:
            tree = ET.parse(glif_path)
            root = tree.getroot()
            for anchor_elem in root.findall('.//anchor'):
                name = anchor_elem.get('name')
                x = anchor_elem.get('x')
                y = anchor_elem.get('y')
                if name and x is not None and (y is not None):
                    anchors.append(GlyphAnchor(glyph_name=glyph_name, anchor_name=name, x=float(x), y=float(y)))
        except ET.ParseError as e:
            print(f'Warning: Could not parse {glif_path}: {e}')
        except (ValueError, TypeError) as e:
            print(f'Warning: Invalid anchor data in {glif_path}: {e}')
        return anchors

    def get_encoded_glyph_names(self) -> Set[str]:
        """Return glyph names with Unicode assignments from the UFO."""
        contents_path = self.glyphs_dir / 'contents.plist'
        glyph_files = self._parse_contents_plist(contents_path) if contents_path.exists() else {f.stem: f.name for f in self.glyphs_dir.glob('*.glif')}
        return {name for name, filename in glyph_files.items() if ET.parse(self.glyphs_dir / filename).getroot().find('unicode') is not None}

    def get_glyph_names(self) -> List[str]:
        """
        Get list of all glyph names in UFO.

        Returns:
            List of glyph names
        """
        contents_path = self.glyphs_dir / 'contents.plist'
        if contents_path.exists():
            return list(self._parse_contents_plist(contents_path).keys())
        else:
            return [f.stem for f in self.glyphs_dir.glob('*.glif')]

def read_anchor_file(file_path: str) -> List[GlyphAnchor]:
    """
    Read anchors from tab-separated anchor file (anchors_NEW format).

    Format: glyph_name<TAB>anchor_name<TAB>x<TAB>y

    Args:
        file_path: Path to anchor file

    Returns:
        List of GlyphAnchor objects
    """
    anchors = []
    with open(file_path, 'r', encoding='utf-8') as f:
        for line_num, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            parts = line.split('\t')
            if len(parts) >= 4:
                try:
                    glyph_name = parts[0]
                    anchor_name = parts[1]
                    x = float(parts[2])
                    y = float(parts[3])
                    anchors.append(GlyphAnchor(glyph_name=glyph_name, anchor_name=anchor_name, x=x, y=y))
                except (ValueError, IndexError) as e:
                    print(f'Warning: Invalid anchor data at line {line_num}: {e}')
    return anchors
