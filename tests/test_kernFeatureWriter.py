import defcon
import pytest
import sys

from afdko.fdkutils import get_temp_dir_path
from pathlib import Path


sys.path.append("..")
from kernFeatureWriter import *


TEST_DIR = Path(__file__).parent
TEMP_DIR = Path(get_temp_dir_path())


def run_local(input, args):
    if input is None:
        a = None
    elif isinstance(input, defcon.Font):
        a = UFOKernAdapter(input)
    else:
        a = DesignspaceKernAdapter(input)
    return run(a, args)


class Dummy(object):
    '''
    for ad-hoc arguments
    '''
    pass


def read_file(path):
    '''
    Read a file, split lines into a list, close the file.
    '''

    with open(path, 'r', encoding='utf-8') as f:
        data = f.read().splitlines()
    return data


# unit tests
# ----------

def test_get_args():
    # args through argparse
    input_ufo = str(TEST_DIR / 'kern_example.ufo')
    argparse_args = vars(get_args([input_ufo]))
    # hard-coded dummy arguments
    dummy_args = Defaults().__dict__
    dummy_args['input_file'] = input_ufo
    assert argparse_args == dummy_args


def test_make_header():
    kfw = run_local(None, None)
    dummy_args = Dummy()
    dummy_args.min_value = 1
    dummy_args.write_timestamp = False
    header = kfw.make_header(dummy_args)
    assert len(header) == 2
    assert header[0] == '# PS Name: None'
    dummy_args.write_timestamp = True
    header = kfw.make_header(dummy_args)
    assert header[0].startswith('# Created:')


def test_dict2pos(tmp_path):
    ufo_path = TEST_DIR / 'kern_example.ufo'
    f = defcon.Font(ufo_path)
    args = Defaults()
    args.input_file = ufo_path
    args.output_name = tmp_path / 'kern.fea'
    kfw = run_local(f, args)
    kfw.write_trimmed_pairs = False

    pv_dict = {
        ('A', 'V'): 3,
        ('A', 'X'): 2,
        ('A', 'A'): 1,
    }

    assert kfw._dict2pos(pv_dict) == (
        'pos A A 1;\n'
        'pos A V 3;\n'
        'pos A X 2;'
    )
    assert kfw._dict2pos(pv_dict, minimum=2) == (
        'pos A V 3;\n'
        'pos A X 2;'
    )
    assert kfw._dict2pos(pv_dict, rtl=True) == (
        'pos A A <1 0 1 0>;\n'
        'pos A V <3 0 3 0>;\n'
        'pos A X <2 0 2 0>;'
    )
    kfw.write_trimmed_pairs = True
    assert kfw._dict2pos(pv_dict, minimum=2) == (
        '# pos A A 1;\n'
        'pos A V 3;\n'
        'pos A X 2;'
    )


def test_remap_name():
    ufo_path = TEST_DIR / 'kern_example.ufo'
    a = UFOKernAdapter(defcon.Font(ufo_path))
    kp = KernProcessor(a)
    assert kp._remap_name('public.kern1.example') == '@MMK_L_example'
    assert kp._remap_name('public.kern1.@MMK_L_example') == '@MMK_L_example'
    assert kp._remap_name('public.kern2.example') == '@MMK_R_example'
    assert kp._remap_name('public.kern2.@MMK_R_example') == '@MMK_R_example'
    assert kp._remap_name('@example') == '@example'


def test_remap_groups():
    ufo_path = TEST_DIR / 'kern_example.ufo'
    f = defcon.Font(ufo_path)

    groups_l = {
        gr: gl for gr, gl in f.groups.items() if gr.startswith('public.kern1')}
    groups_r = {
        gr: gl for gr, gl in f.groups.items() if gr.startswith('public.kern2')}
    groups_other = {
        gr: gl for gr, gl in f.groups.items() if gr not in groups_l.keys() | groups_r.keys()}

    expected_groups_l = {
        gr.replace('public.kern1.', '@MMK_L_'): gl for gr, gl in groups_l.items()}
    expected_groups_r = {
        gr.replace('public.kern2.', '@MMK_R_'): gl for gr, gl in groups_r.items()}
    kp = KernProcessor(UFOKernAdapter(f))

    assert kp._remap_groups(groups_l) == expected_groups_l
    assert kp._remap_groups(groups_r) == expected_groups_r
    assert kp._remap_groups(groups_other) == groups_other


def test_remap_kerning():
    ufo_path = TEST_DIR / 'kern_example.ufo'
    f = defcon.Font(ufo_path)

    # https://stackoverflow.com/a/15175239
    import re
    remapped_pairs = []
    replacements = {
        'public.kern1.': '@MMK_L_',
        'public.kern2.': '@MMK_R_'
    }
    regex = re.compile("(%s)" % "|".join(map(re.escape, replacements.keys())))
    for pair in f.kerning.keys():
        new_pair = regex.sub(
            lambda mo: replacements[mo.group()], ' '.join(pair)).split()
        remapped_pairs.append(tuple(new_pair))

    kp = KernProcessor(UFOKernAdapter(f))
    assert list(kp._remap_kerning(f.kerning).keys()) == remapped_pairs


def test_sanityCheck(capsys):
    '''
    somehow trigger that sanity check (not sure how useful)
    '''
    ufo_path = TEST_DIR / 'kern_example.ufo'
    f = defcon.Font(ufo_path)
    kp = KernProcessor(UFOKernAdapter(f))
    kp.pairs_processed = ['some pair']
    kp.kerning = f.kerning
    kp._sanityCheck()
    out, err = capsys.readouterr()
    assert 'Something went wrong' in out


# integration tests
# -----------------

def test_no_kerning(capsys):
    ufo_path = TEST_DIR / 'kern_example.ufo'
    f = defcon.Font(ufo_path)
    f.kerning.clear()
    args = Defaults()
    run_local(f, args)
    out, err = capsys.readouterr()
    assert f'has no kerning' in out


def test_all_zero(capsys):
    ufo_path = TEST_DIR / 'kern_all_zero_value.ufo'
    f = defcon.Font(ufo_path)
    args = Defaults()
    run_local(f, args)
    out, err = capsys.readouterr()
    assert f'All kerning values are zero' in out


def test_default():
    '''
    normal LTR test with no options
    '''
    args = Defaults()
    ufo_path = TEST_DIR / 'kern_example.ufo'
    fea_example = TEST_DIR / 'kern_example.fea'
    fea_temp = TEMP_DIR / fea_example.name
    args.input_file = ufo_path
    args.output_name = fea_temp
    f = defcon.Font(ufo_path)
    run_local(f, args)
    assert read_file(fea_temp) == read_file(fea_example)

    '''
    test with --dissolve_single option, which should not make a difference
    for this UFO (no single-item groups)
    '''
    args.dissolve_single = True
    run_local(f, args)
    assert read_file(fea_temp) == read_file(fea_example)


def test_default_ufo2():
    '''
    normal LTR test for a UFO2 file
    '''
    args = Defaults()
    ufo_path = TEST_DIR / 'kern_example_ufo2.ufo'
    fea_example = TEST_DIR / 'kern_example.fea'
    fea_temp = TEMP_DIR / fea_example.name
    args.input_file = ufo_path
    args.output_name = fea_temp
    f = defcon.Font(ufo_path)
    run_local(f, args)
    assert read_file(fea_temp) == read_file(fea_example)


def test_main():
    '''
    same as test_default, using the main() path into the module
    '''
    ufo_path = TEST_DIR / 'kern_example.ufo'
    fea_example = TEST_DIR / 'kern_example.fea'
    fea_temp = TEMP_DIR / fea_example.name
    args = Defaults()
    args.input_file = ufo_path
    args.output_name = fea_temp
    main([str(ufo_path), '--output_name', str(fea_temp)])
    assert read_file(fea_example) == read_file(fea_temp)


def test_phantom_input_ufo(capsys, tmp_path):
    '''
    non-existent input UFO
    '''
    ufo_path = TEST_DIR / 'phantom.ufo'
    args = Defaults()
    args.input_file = ufo_path
    with pytest.raises(SystemExit):
        main([str(ufo_path), '--output_name', str(tmp_path / 'kern.fea')])
    out, err = capsys.readouterr()
    assert 'phantom.ufo does not exist' in err


def test_invalid_input_file(capsys, tmp_path):
    '''
    invalid input file
    '''
    ufo_path = TEST_DIR / 'some_file.xxx'
    args = Defaults()
    args.input_file = ufo_path
    with pytest.raises(SystemExit):
        main([str(ufo_path), '--output_name', str(tmp_path / 'kern.fea')])
    out, err = capsys.readouterr()
    assert 'Unrecognized input file type' in err


def test_default_rtl():
    args = Defaults()
    ufo_path = TEST_DIR / 'kern_example_rtl.ufo'
    fea_example = TEST_DIR / 'kern_example_rtl.fea'
    fea_temp = TEMP_DIR / fea_example.name
    args.input_file = ufo_path
    args.output_name = fea_temp
    f = defcon.Font(ufo_path)
    run_local(f, args)
    assert read_file(fea_temp) == read_file(fea_example)


def test_subtable():
    '''
    test writing a file with subtable breaks
    '''
    args = Defaults()
    ufo_path = TEST_DIR / 'kern_example.ufo'
    fea_example = TEST_DIR / 'kern_example_subs.fea'
    fea_temp = TEMP_DIR / fea_example.name
    args.input_file = ufo_path
    args.write_subtables = True
    args.subtable_size = 128
    args.output_name = fea_temp
    f = defcon.Font(ufo_path)
    run_local(f, args)
    assert read_file(fea_temp) == read_file(fea_example)


def test_subtable_rtl():
    '''
    test writing a file with subtable breaks
    '''
    args = Defaults()
    ufo_path = TEST_DIR / 'kern_example_rtl.ufo'
    fea_example = TEST_DIR / 'kern_example_rtl_subs.fea'
    fea_temp = TEMP_DIR / fea_example.name
    args.input_file = ufo_path
    args.write_subtables = True
    args.subtable_size = 128
    args.output_name = fea_temp
    f = defcon.Font(ufo_path)
    run_local(f, args)
    assert read_file(fea_temp) == read_file(fea_example)


def test_dissolve():
    '''
    test dissolving single-glyph groups
    '''
    args = Defaults()
    ufo_path = TEST_DIR / 'kern_AV.ufo'
    fea_example_singletons = TEST_DIR / 'kern_AV_singletons.fea'
    fea_temp_singletons = TEMP_DIR / fea_example_singletons.name
    fea_example_dissolved = TEST_DIR / 'kern_AV_dissolved.fea'
    fea_temp_dissolved = TEMP_DIR / fea_example_dissolved.name
    args.input_file = ufo_path
    args.output_name = fea_temp_singletons
    f = defcon.Font(ufo_path)
    run_local(f, args)
    assert read_file(fea_temp_singletons) == read_file(fea_example_singletons)

    args.dissolve_single = True
    args.output_name = fea_temp_dissolved
    run_local(f, args)
    assert read_file(fea_temp_dissolved) == read_file(fea_example_dissolved)


def test_left_side_exception():
    '''
    test a kerning exception of a single member of a left-side group
    (Adieresis for the A-group, Oslash for the O-group) to a right-side item.
    '''
    args = Defaults()
    ufo_path = TEST_DIR / 'kern_left_side_exception.ufo'
    fea_example = TEST_DIR / 'kern_left_side_exception.fea'
    fea_temp = TEMP_DIR / fea_example.name
    args.input_file = ufo_path
    args.output_name = fea_temp
    f = defcon.Font(ufo_path)
    run_local(f, args)
    assert read_file(fea_temp) == read_file(fea_example)


def test_unused_groups():
    ufo_path = TEST_DIR / 'kern_unused_groups.ufo'
    fea_example = TEST_DIR / 'kern_unused_groups.fea'
    fea_temp = TEMP_DIR / fea_example.name
    f = defcon.Font(ufo_path)
    args = Defaults()
    args.input_file = ufo_path
    args.output_name = fea_temp
    run_local(f, args)
    assert read_file(fea_example) == read_file(fea_temp)


def test_ignored_groups():
    '''
    group/group kern value is 0, all pairs are exceptions
    '''
    ufo_path = TEST_DIR / 'kern_ignored_groups.ufo'
    fea_example = TEST_DIR / 'kern_ignored_groups.fea'
    fea_temp = TEMP_DIR / fea_example.name
    f = defcon.Font(ufo_path)
    args = Defaults()
    args.input_file = ufo_path
    args.output_name = fea_temp
    run_local(f, args)
    assert read_file(fea_example) == read_file(fea_temp)


def test_no_groups():
    '''
    input file with no groups at all
    '''
    ufo_path = TEST_DIR / 'kern_no_groups.ufo'
    fea_example = TEST_DIR / 'kern_no_groups.fea'
    fea_temp = TEMP_DIR / fea_example.name
    f = defcon.Font(ufo_path)
    args = Defaults()
    args.input_file = ufo_path
    args.output_name = fea_temp
    run_local(f, args)
    assert read_file(fea_example) == read_file(fea_temp)


def test_ss4_exceptions():
    '''
    This contains most exceptions from SS4.
    '''
    ufo_path = TEST_DIR / 'kern_ss4_exceptions.ufo'
    fea_example = TEST_DIR / 'kern_ss4_exceptions.fea'
    fea_temp = TEMP_DIR / fea_example.name
    f = defcon.Font(ufo_path)
    args = Defaults()
    args.input_file = ufo_path
    args.output_name = fea_temp
    run_local(f, args)
    assert read_file(fea_example) == read_file(fea_temp)


def test_mock_rtl():
    '''
    A mock RTL project (mirrored version of ss4_exceptions)
    '''
    ufo_path = TEST_DIR / 'kern_mock_rtl.ufo'
    fea_example = TEST_DIR / 'kern_mock_rtl.fea'
    fea_temp = TEMP_DIR / fea_example.name
    f = defcon.Font(ufo_path)
    args = Defaults()
    args.input_file = ufo_path
    args.output_name = fea_temp
    run_local(f, args)
    assert read_file(fea_example) == read_file(fea_temp)


def test_example_trim(capsys):
    ufo_path = TEST_DIR / 'kern_example.ufo'
    fea_example = TEST_DIR / 'kern_example_trim.fea'
    fea_temp = TEMP_DIR / fea_example.name
    f = defcon.Font(ufo_path)
    args = Defaults()
    args.input_file = ufo_path
    args.output_name = fea_temp
    args.min_value = 100
    args.write_trimmed_pairs = True
    run_local(f, args)

    out, err = capsys.readouterr()
    assert 'Trimmed pairs: 33' in out

    assert read_file(fea_example) == read_file(fea_temp)


def test_nightmare(capsys):
    '''
    A nightmare project which contains many problems in groups and kerning
    '''
    ufo_path = TEST_DIR / 'kern_nightmare.ufo'
    fea_example = TEST_DIR / 'kern_nightmare.fea'
    fea_temp = TEMP_DIR / fea_example.name
    f = defcon.Font(ufo_path)
    args = Defaults()
    args.input_file = ufo_path
    args.output_name = fea_temp
    run_local(f, args)
    assert read_file(fea_example) == read_file(fea_temp)

    out, err = capsys.readouterr()
    print(out)
    expected_output = (
        'group public.kern1.empty is empty\n'
        'group public.kern2.empty is empty\n'
        'group public.kern1.invalid ignored because none of its glyphs are in the font: [a]\n'
        'group public.kern1.lowercase ignored because none of its glyphs are in the font: [x, y, z]\n'
        'pair (A public.kern2.invalid) references invalid group public.kern2.invalid\n'
        'pair (public.kern1.LAT_A a) references non-existent glyph a\n'
        'pair (public.kern1.empty a) references invalid group public.kern1.empty\n'
        'pair (public.kern1.empty a) references non-existent glyph a\n'
    )
    assert expected_output in out


def test_ignore_suffix():
    ufo_path = TEST_DIR / 'kern_suffix.ufo'
    fea_example = TEST_DIR / 'kern_suffix_present.fea'
    fea_temp = TEMP_DIR / fea_example.name
    f = defcon.Font(ufo_path)
    args = Defaults()
    args.input_file = ufo_path
    args.output_name = fea_temp
    run_local(f, args)
    assert read_file(fea_example) == read_file(fea_temp)

    fea_example = TEST_DIR / 'kern_suffix_ignored.fea'
    fea_temp = TEMP_DIR / fea_example.name
    args.ignore_suffix = '.cxt'
    args.output_name = fea_temp
    run_local(f, args)
    assert read_file(fea_example) == read_file(fea_temp)


def test_rtl_prefix_tags():
    assert is_rtl_group('public.kern1.ARA_alef')
    assert is_rtl_group('public.kern2.HEB_bet')
    assert is_rtl_group('@MMK_L_ARA_alef')
    assert is_rtl_group('@MMK_R_HEB_bet')
    assert not is_rtl_group('public.kern1.LAT_A')


def test_designspace_group_order_cycle_returns_list():
    f1 = defcon.Font()
    f2 = defcon.Font()
    for f in (f1, f2):
        f.newGlyph('a')
        f.newGlyph('b')
    f1.groups['public.kern1.g'] = ['a', 'b']
    f2.groups['public.kern1.g'] = ['b', 'a']
    adapter = DesignspaceKernAdapter.__new__(DesignspaceKernAdapter)
    adapter.fonts = [f1, f2]
    groups = adapter.groups()
    assert isinstance(groups['public.kern1.g'], list)
    assert set(groups['public.kern1.g']) == {'a', 'b'}


def test_rtl_only_subtables_uses_rtl_counter(tmp_path, capsys):
    f = defcon.Font()
    for name in ('alef', 'beh'):
        f.newGlyph(name)
    f.groups['public.kern1.ARA_a'] = ['alef']
    f.groups['public.kern2.ARA_b'] = ['beh']
    f.kerning[('public.kern1.ARA_a', 'public.kern2.ARA_b')] = -20
    ufo_path = tmp_path / 'rtl_only.ufo'
    f.save(ufo_path)
    out_fea = tmp_path / 'kern.fea'
    args = Defaults()
    args.input_file = ufo_path
    args.output_name = out_fea
    args.write_subtables = True
    run_local(defcon.Font(ufo_path), args)
    out, _ = capsys.readouterr()
    assert '1 subtables created' in out
    assert out_fea.exists()


def test_sanitizer_drops_only_bad_glyphs_in_source_order(capsys):
    f = defcon.Font()
    for name in ('A', 'B', 'C', 'V'):
        f.newGlyph(name)
    f.groups['public.kern1.first'] = ['A', 'missing']
    f.groups['public.kern1.second'] = ['A', 'B']
    f.groups['public.kern2.right'] = ['V']
    f.kerning[('public.kern1.first', 'public.kern2.right')] = -40
    f.kerning[('public.kern1.second', 'public.kern2.right')] = -20
    ks = KerningSanitizer(UFOKernAdapter(f))
    ks.report()
    out, _ = capsys.readouterr()
    assert ks.groups['public.kern1.first'] == ['A']
    assert ks.groups['public.kern1.second'] == ['B']
    assert ('public.kern1.first', 'public.kern2.right') in ks.kerning
    assert ('public.kern1.second', 'public.kern2.right') in ks.kerning
    assert 'missing glyph(s) dropped: [missing]' in out
    assert 'glyph A dropped from group public.kern1.second: double-mapped on left side (kept in group public.kern1.first)' in out


def test_decimal_kern_values_round_and_warn(capsys):
    f = defcon.Font()
    adapter = UFOKernAdapter(f)
    assert adapter.value_string(12.0) == '12'
    assert capsys.readouterr().err == ''
    assert adapter.value_string(12.5) == '12'
    assert 'warning: decimal kern value 12.5 rounded to 12' in capsys.readouterr().err
    with pytest.raises(ValueError):
        adapter.value_string(float('nan'))


def test_quiet_mode_suppresses_routine_output(tmp_path, capsys):
    ufo_path = TEST_DIR / 'kern_example.ufo'
    out_fea = tmp_path / 'kern.fea'
    args = Defaults()
    args.input_file = ufo_path
    args.output_name = out_fea
    run(UFOKernAdapter(defcon.Font(ufo_path)), args, verbose=False)
    out, err = capsys.readouterr()
    assert out == ''
    assert 'warning: kerning source has' in err
    assert out_fea.exists()


def test_directory_output_writes_default_kern_fea(tmp_path):
    ufo_path = TEST_DIR / 'kern_example.ufo'
    args = Defaults()
    args.input_file = ufo_path
    args.output_name = tmp_path
    run(UFOKernAdapter(defcon.Font(ufo_path)), args, verbose=False)
    assert (tmp_path / Defaults().output_name).exists()








