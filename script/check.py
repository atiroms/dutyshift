"""Readable views of the collected answers, for people to look things up in (availability_duty.csv
and availability_member.csv): nothing reads them back."""
import pandas as pd


def check_availability_duty(d_member, d_availability):
    """Who can take each slot: ids, names and email addresses."""
    dict_name_jpn = dict(zip(d_member['id_member'], d_member['name_jpn']))
    dict_email = dict(zip(d_member['id_member'], d_member['email']))
    l_row = []
    for date_duty, row in d_availability.iterrows():
        l_member = [int(m) for m in row.index[row > 0]]
        l_row.append([', '.join(str(m) for m in l_member), ', '.join(dict_name_jpn[m] for m in l_member),
                      ', '.join(dict_email[m] for m in l_member if dict_email[m])])
    return pd.DataFrame(l_row, index=d_availability.index, columns=['str_member', 'str_member_jpn', 'str_member_mail'])


def check_availability_member(d_member, d_availability):
    """Which slots each doctor can take."""
    l_row = [[id_member, name, ', '.join(d_availability.index[d_availability[id_member] > 0])]
             for id_member, name in zip(d_member['id_member'], d_member['name_jpn']) if id_member in d_availability.columns]
    return pd.DataFrame(l_row, columns=['id_member', 'name_jpn', 'str_date_duty'])
